"""Name binding shared by both passes: which declaration a written name means (fast pass), and which
declaration an elaborated constant belongs to (deep pass).

A Lean declaration is keyed by its full name. A private one is visible only in its own file, and two files may
each have a private `helper`, so a private declaration is keyed by its module too (`ids.decl_id`)."""

from __future__ import annotations

from dataclasses import dataclass

_LABELS = {
    "theorem": "Theorem", "axiom": "Theorem",
    "def": "Function", "instance": "Function", "opaque": "Function",
    "structure": "Struct", "class": "Class", "inductive": "Inductive",
}
TYPE_LABELS = ("Struct", "Class", "Inductive")


def label_of(kind: str) -> str:
    return _LABELS[kind]


@dataclass(frozen=True)
class Target:
    name: str  # full name
    module: str  # the module that defines it
    private: bool
    label: str


class DeclIndex:
    """Every declaration of the project by full name, plus the constructor/field names of each type."""

    def __init__(self) -> None:
        self.public: dict[str, Target] = {}
        self.private: dict[tuple[str, str], Target] = {}  # (module, name) -> target
        self.members: dict[str, set[str]] = {}  # type full name -> its constructor / field names

    def add(self, target: Target, members: list[str] | None = None) -> None:
        """Register a declaration. The first one added under a name wins (callers add in file-path order), and
        only the winner's members count, so a name two files both declare binds the same way however the
        index was assembled (a full ingest, or the graph plus a resync's files)."""
        table, key = (self.private, (target.module, target.name)) if target.private else (self.public, target.name)
        if key in table:
            return
        table[key] = target
        if members:
            self.members.setdefault(target.name, set(members))

    def get(self, name: str, module: str) -> Target | None:
        """The declaration `name` names when written in `module`: its own private one first, as Lean does."""
        return self.private.get((module, name)) or self.public.get(name)

    def lookup(self, written: str, module: str, scopes: list[str]) -> Target | None:
        """Bind a written name as Lean's name resolution does, innermost scope first: each enclosing
        namespace (`scopes`, longest first), then each `open`ed one, then the root. A `T.ctor` / `T.field`
        that is no declaration of its own binds the type `T`."""
        for scope in scopes:
            full = f"{scope}.{written}" if scope else written
            hit = self.get(full, module)
            if hit is not None:
                return hit
            head, _, last = full.rpartition(".")
            if head and last in self.members.get(head, ()):
                hit = self.get(head, module)
                if hit is not None:
                    return hit
        return None

    def owner(self, name: str, module: str | None) -> Target | None:
        """The declaration an elaborated constant belongs to: itself, else its nearest ancestor -- an
        auxiliary (`f._f`, `f.match_1`, `f.eq_1`), a constructor or a projection (`T.mk`, `T.key`) belongs to
        `f` / `T`. `module` is set for a private constant (its defining module), None for a public one."""
        cur = name
        while cur:
            hit = self.private.get((module, cur)) if module is not None else self.public.get(cur)
            if hit is not None:
                return hit
            cur = cur.rpartition(".")[0]
        return None


def unmangle(raw: str) -> tuple[str, str | None]:
    """(name, module) of a constant as Lean prints it: a private `_private.M.N.0.foo` is `foo` of module `M.N`;
    a public name has no module (None)."""
    if not raw.startswith("_private."):
        return raw, None
    parts = raw.split(".")
    try:
        cut = parts.index("0", 1)
    except ValueError:
        return raw, None
    return ".".join(parts[cut + 1:]), ".".join(parts[1:cut])


def scopes_for(namespace: str, decl_name: str, opens: list[str]) -> list[str]:
    """Where a name written in a declaration is looked up, innermost first. A dotted declaration name opens
    its prefix for the body (`def Tree.insert` sees `Tree.*` unqualified), as Lean does."""
    out: list[str] = []
    prefix = decl_name.rpartition(".")[0]
    parts = prefix.split(".") if prefix else []
    for k in range(len(parts), 0, -1):
        out.append(".".join(parts[:k]))
    ns = namespace.split(".") if namespace else []
    for k in range(len(ns), 0, -1):
        cand = ".".join(ns[:k])
        if cand not in out:
            out.append(cand)
    for o in reversed(opens):
        if o not in out:
            out.append(o)
    out.append("")
    return out
