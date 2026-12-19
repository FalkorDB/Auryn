"""Canonical id scheme for the Tcl graph, in the other ingestors' shape (root at `tcl://<project>`,
ids embed names) so one graph can hold every language with interchangeable node ids.

- **No package or type tier.** A proc hangs off the file that defines it.
- **Namespaced names.** A proc defined in `namespace eval ns {...}` (or as `proc ns::name`) is
  named `ns::name`, `::` and all; a global proc is its bare name. Case-preserving.
- **No parameter signature.** Tcl procs can't be overloaded, so the name is the identity."""

from __future__ import annotations


def project_id(project_name: str) -> str:
    return f"tcl://{project_name}"


def norm_path(path: str) -> str:
    """A path as File ids, `File.path` and the incremental scope keys spell it: `/`-separated,
    without a leading `./` -- but keeping a file name's own leading dot (`.helper.tcl`)."""
    path = path.replace(chr(92), "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def file_id(proj_id: str, rel_path: str) -> str:
    return f"{proj_id}/file/{norm_path(rel_path)}"


def function_id(file_id_: str, name: str) -> str:
    return f"{file_id_}.func.{name}"


# -- cross-repo linkage (ADR 0004) -------------------------------------------------------
# A proc is called by its (namespace-qualified) name from any file that has sourced its
# definition, so its cross-repo identity is that name: both the id of the placeholder an
# unresolved call points at and the `linkage_key` of the real proc.
def extern_function_key(name: str) -> str:
    return f"extern://tcl/{name}"


def extern_file_key(path: str) -> str:
    """Placeholder id for a `source`d file that is not part of the ingested project."""
    return f"extern://tcl/file/{path.replace(chr(92), '/')}"
