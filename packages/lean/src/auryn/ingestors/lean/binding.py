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
    # A private declaration's Lake project (the directory holding its lakefile); "" for a public one. Two
    # projects may each have a module `Main` with its own private `helper`, which Lean keeps apart.
    root: str = ""


class DeclIndex:
    """Every declaration of the project by full name, plus the constructor/field names of each type.

    A public name several files declare keeps every declarer, ordered by file path: the first VISIBLE one
    (see `lookup`) is the binding, and the first overall is the node's winner (resolution.py). Keeping them
    all, ordered by path, makes a resync -- the graph's declarers plus the re-emitted files' -- bind exactly
    as a full ingest does, whatever order they were added in."""

    def __init__(self) -> None:
        # name -> [(declaring file path, target, the declaring file's Lake root)]
        self._public: dict[str, list[tuple[str, Target, str]]] = {}
        self.private: dict[tuple[str, str, str], Target] = {}  # (root, module, name) -> target
        self._private_roots: dict[str, set[str]] = {}  # module -> the Lake roots declaring privates in it
        self._members: dict[Target, set[str]] = {}  # a type -> its constructor / field names
        # (Lake root, module) -> the module names it imports (directly); None = unknown (no restriction)
        self.imports: dict[tuple[str, str], set[str]] | None = None
        self._roots_of: dict[str, set[str]] = {}  # module name -> the Lake roots that have such a module
        self._visible: dict[tuple[str, str], set[tuple[str, str]]] = {}

    @property
    def public(self) -> dict[str, Target]:
        """The winner (first declarer by path) of every public name."""
        return {name: decls[0][1] for name, decls in self._public.items()}

    def add(self, target: Target, members: list[str] | None = None, path: str = "", root: str = "") -> None:
        """Register a declaration from the file at `path`. A private name is unique to its Lake root and
        module."""
        if target.private:
            key = (target.root, target.module, target.name)
            if key in self.private:
                return
            self.private[key] = target
            self._private_roots.setdefault(target.module, set()).add(target.root)
        else:
            decls = self._public.setdefault(target.name, [])
            if any(t == target and r == root for _, t, r in decls):
                return
            decls.append((path, target, root))
            decls.sort(key=lambda pt: pt[0])
        if members:
            self._members.setdefault(target, set(members))

    def members(self, target: Target) -> set[str]:
        return self._members.get(target, set())

    def set_imports(self, imports: dict[tuple[str, str], set[str]]) -> None:
        """Restrict binding to what a module can see: itself and everything it imports, transitively (Lean
        makes no other module's declarations visible). Keyed by (Lake root, module): two Lake projects may
        each have a `Main` with different imports. An `import X` written in root `r` means `r`'s own `X`
        when it has one, else any root's `X` (a Lake dependency in the same repo). Modules outside the
        project don't appear here."""
        self.imports = imports
        self._roots_of = {}
        for r, m in imports:
            self._roots_of.setdefault(m, set()).add(r)
        self._visible = {}

    def visible(self, module: str, root: str = "") -> set[tuple[str, str]] | None:
        if self.imports is None:
            return None
        start = (root, module)
        if start not in self._visible:
            seen, stack = {start}, [start]
            while stack:
                r, m = stack.pop()
                for imp in self.imports.get((r, m), ()):
                    targets = {(r, imp)} if r in self._roots_of.get(imp, ()) else \
                        {(r2, imp) for r2 in self._roots_of.get(imp, ())}
                    for t in targets - seen:
                        seen.add(t)
                        stack.append(t)
            self._visible[start] = seen
        return self._visible[start]

    def get(self, name: str, module: str, root: str = "") -> Target | None:
        """The declaration `name` names when written in `module` of Lake root `root`: its own private one
        first, as Lean does, then the first declarer (by path) among the (root, module)s it can see."""
        hit = self.private.get((root, module, name))
        if hit is not None:
            return hit
        vis = self.visible(module, root)
        for _path, t, r in self._public.get(name, ()):
            if vis is None or (r, t.module) in vis:
                return t
        return None

    def lookup(self, written: str, module: str, scopes: list[str], root: str = "") -> Target | None:
        """Bind a written name as Lean's name resolution does, innermost scope first: each enclosing
        namespace (`scopes`, longest first), then each `open`ed one, then the root. A `T.ctor` / `T.field`
        that is no declaration of its own binds the type `T`. `_root_.x` names the root `x` only. An open
        entry may be restricted (see `scanner._open_entries`): `A|-x` hides `x`, `A|+x` opens only `x`,
        `A|=y:x` makes `y` mean `A.x`."""
        if written.startswith("_root_."):
            written, scopes = written[len("_root_."):], [""]
        head, _, tail = written.partition(".")
        for scope in scopes:
            ns, _, restriction = scope.partition("|")
            name = written
            if restriction:
                kind, names = restriction[0], restriction[1:]
                if kind == "=":
                    renames = dict(p.split(":", 1) for p in names.split(",") if ":" in p)
                    if head not in renames:
                        continue
                    name = renames[head] + ("." + tail if tail else "")
                elif kind == "-" and head in names.split(",") or kind == "+" and head not in names.split(","):
                    continue
            full = f"{ns}.{name}" if ns else name
            hit = self.get(full, module, root)
            if hit is not None:
                return hit
            owner_name, _, last = full.rpartition(".")
            if owner_name:
                owner = self.get(owner_name, module, root)
                if owner is not None and last in self.members(owner):
                    return owner
        return None

    def owner(self, name: str, module: str | None, root: str = "") -> Target | None:
        """The declaration an elaborated constant belongs to: itself, else its nearest ancestor -- an
        auxiliary (`f._f`, `f.match_1`, `f.eq_1`), a constructor or a projection (`T.mk`, `T.key`) belongs to
        `f` / `T`. `module` is set for a private constant (its defining module), None for a public one. A
        private constant is looked up in `root` (the user's Lake root) first, then in any other root that
        declares privates in that module -- the constant may live in another Lake project."""
        roots = [root] + sorted(self._private_roots.get(module, set()) - {root}) if module is not None else []
        cur = name
        while cur:
            if module is not None:
                hit = next((t for r in roots if (t := self.private.get((r, module, cur))) is not None), None)
            else:
                decls = self._public.get(cur)
                hit = decls[0][1] if decls else None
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
