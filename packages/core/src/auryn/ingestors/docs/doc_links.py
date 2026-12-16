"""Doc-comment links -- the half of the `docs` stitch that resolves what code says about code (ADR 0009).

Each language ingestor reads the links in a symbol's doc comment (`{@link Foo#bar}`, `[Foo.bar]`,
``Foo/bar``, `:class:`pkg.Foo``) with its doc standard's parser (`core.doclinks`) and stores the targets
on the symbol as `doc_links`. The symbol itself MENTIONS what they name (`via: doc_link`). A doc tool
resolves such a link in the scope of the comment -- the documented symbol's class, then its file, package
and project -- so the match is the candidate nearest the documented symbol in the containment its id
spells (`resolution: scope`). `#bar` / `Self::bar` is a member of its own type, else of a type enclosing
it, else of a supertype (`member`); a qualified link matches by container chain, by an inherited member,
or by the folders of the candidate's file (`qualified`). Candidates equally near are `several`; a link
that matches nothing becomes one of the stitch's placeholders.

Besides what matching.py reads for every name, it reads each symbol's `doc_links`, the `imports` a File
stores (Java and Go), the `EXTENDS`/`IMPLEMENTS`/`EMBEDS` edges between types, and where a symbol is: its
`file_path` or `file`, or the File that DEFINES it or one of its containers."""

from __future__ import annotations

import os
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace

from auryn.core.doclinks import signature_key
from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, semantic_label
from auryn.ingestors.docs.matching import (
    CHUNK,
    Candidate,
    Containers,
    Owners,
    Schema,
    outermost,
    qualified_match,
    same_name,
    symbol_keys,
)

# How a doc link writes a path: `Foo.bar` (Java, Kotlin, C#, JS, Go, Python), `Foo#bar` (Javadoc, JSDoc),
# `a::b::C` (Rust), `Foo/bar` (DocC), `encoding/json.Marshal` (a Go import path).
_SEPARATORS = re.compile(r"::|[#/.]")
# rustdoc's path roots: `crate::a::B`, `super::f`, `self::f` start from a module the scope rule already
# prefers, so the root itself is dropped; `Self::x` is a member of the documented item's own type.
_ROOTS = frozenset({"crate", "super", "self"})
_TYPE_LABELS = frozenset({"Class", "Interface", "Struct", "Enum", "Trait", "Record", "Union", "TypeAlias",
                          "AbstractType", "PrimitiveType"})
# The characters that end one step of an id's containment path (`go://p/package/a.struct.T.method.M(...)`).
_ID_BOUNDARY = frozenset("/.#:(")
# rustdoc and javadoc read a bare name as an item of the module or package, never a member of the
# documented type: that is `Self::close` / `#close`. (Dokka, DocC and C# crefs see members.)
_MEMBER_NEEDS_PATH = frozenset({"rust", "java"})
_MEMBER_LINK_LABELS = frozenset({"Method", "Field", "EnumMember", "Property"})
# The languages whose doc links name one another's symbols: Kotlin and Java share the JVM; Rust links and
# calls C (a `#define` macro, an FFI function), and C++ includes C.
_SHARED_DOC_LANGUAGES = (frozenset({"java", "kotlin"}), frozenset({"c", "cpp", "rust"}))
# The edges along which a type inherits its supertypes' members: javadoc resolves `#nullSafe()` in a
# subclass to the superclass's method, rustdoc `Self::next` to a trait's provided method.
_INHERITS = ("EXTENDS", "IMPLEMENTS", "EMBEDS")
_INHERIT_DEPTH = 6
# How many enclosing types up a type is read before its chain counts as unproven (`Outer.Mid.Inner` is two).
_ENCLOSING_DEPTH = 16
# The containers a type's chain of enclosing types ends at: the package, module or project it is written under.
_PACKAGE_LABELS = frozenset({"Solution", "Project", "Module", "Package", "File", "Namespace", "Crate"})
# How far up a symbol with no file of its own looks for one (a field -> its struct -> its file).
_CONTAINER_HOPS = 3


@dataclass(frozen=True)
class CommentLink:
    """One target in a documented symbol's `doc_links`: `parts` is the path to match (the name last),
    `own_member` marks `#bar` / `Self::bar` -- a member of the documented symbol's own type -- and
    `params` is the parameter list a javadoc or cref link gives (`#bar(int)`), None when it gives none.
    `rooted` is the module root a path starts at (`crate`, `super`, `self`; "" for none): no import
    renames such a path, and `crate::stream` is the crate's own `stream`, not a nested one.

    `alts` are the paths to try instead of `parts`, in order, when an import decides what the link means
    (`TypeToken` -> `com.google.gson.reflect.TypeToken`, then shorter); `globs` the packages its file
    imports whole (`java.util.*`), which pick among candidates the scope rule leaves tied."""

    seq: int
    label: str
    src: str
    proj: str
    text: str
    parts: tuple[str, ...]
    own_member: bool
    params: tuple[str, ...] | None = None
    rooted: str = ""
    macro: bool = False  # `seq!`: only a Macro node can be its target
    alts: tuple[tuple[str, ...], ...] = ()
    globs: tuple[tuple[str, ...], ...] = ()
    exact: bool = False  # `parts` is a whole-path import's full name (see _exact_pool)

    @property
    def name(self) -> str:
        return self.parts[-1]

    @property
    def placeholder(self) -> str:
        """The name a link that resolves to nothing keeps: the most qualified path it was tried as (an
        imported library type keeps its full name, `java.util.List`; a macro its `!`)."""
        return ".".join(self.alts[0] if self.alts else self.parts) + ("!" if self.macro else "")


@dataclass
class CommentLinks:
    """The doc-comment links of one stitch run: each link as its file's imports make it, every path it is
    tried as (`tried`), and the source file of each symbol resolving them reads."""

    links: list[CommentLink]
    tried: list[CommentLink]
    files: dict[str, str]

    def names(self) -> set[str]:
        """The names the stitch's one batched symbol lookup must include for these links."""
        return {link.name for link in self.tried} | {
            link.parts[-2] for link in self.tried if link.exact and len(link.parts) > 1}

    def container_ids(self, symbols) -> list[str]:
        """Ids whose containers resolution reads: the candidates of a qualified link or of a name several
        symbols share, and the documented symbol of a `#member` link (its type is the owner)."""
        ids: set[str] = set()
        for link in self.tried:
            found = _named(link, symbols)
            if link.own_member:
                ids.add(link.src)
                ids.update(c.id for c in found)
            elif len(link.parts) > 1 or len(found) > 1 or link.rooted == "crate":
                ids.update(c.id for c in found)
        return sorted(ids)

    def load(self, writer: GraphWriter, schema: Schema, symbols, containers: Containers) -> None:
        """Read the rest of what resolution needs once the containers are known: the types enclosing the types
        a whole-path import names, the heirs of the types a member may be inherited from, and the files of the
        candidates the scope rule may have to rank."""
        _load_enclosing(writer, schema, containers, _exact_type_ids(self.tried, symbols))
        _load_heirs(writer, schema, containers, _supertype_ids(self.tried, symbols, containers))
        wanted = [i for i in _file_ids(self.tried, symbols, containers) if i not in self.files]
        self.files.update(symbol_files(writer, schema, wanted))

    def resolve(self, symbols, containers: Containers) -> Iterator[tuple[CommentLink, list[Candidate], str, int]]:
        """Yield each link with its targets, how they matched and how many distinct symbols that is."""
        for link in self.links:
            yield (link, *_resolve(link, symbols, containers, self.files))


def commented_symbols(writer: GraphWriter) -> list[tuple[str, str, list[str]]]:
    """The label, id and `doc_links` of every code symbol whose doc comment links to code."""
    rows = writer.ro_query(
        f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.doc_links IS NOT NULL AND NOT n.id STARTS WITH 'extern://' "
        f"RETURN {semantic_label('n')}, n.id, n.doc_links"
    ).result_set
    return [(str(label), str(nid), [str(t) for t in links]) for label, nid, links in rows if label and links]


def read_links(writer: GraphWriter, schema: Schema, owners: Owners, commented, order) -> CommentLinks:
    """The links of every commented symbol, numbered from `order`, each tried through its file's imports
    where the ingestor stores them."""
    links = [link for label, src, targets in commented for link in _parse(label, src, targets, order, owners)]
    imports = _file_imports(writer, schema, owners) if links else {}
    files: dict[str, str] = {}
    if imports:
        files = symbol_files(writer, schema, sorted({link.src for link in links if not link.own_member}))
        links = _through_imports(links, files, imports)
    return CommentLinks(links, [v for link in links for v in _variants(link)], files)


def _parse(label: str, src: str, targets: list[str], order, owners: Owners) -> list[CommentLink]:
    """The links of one symbol's `doc_links`, as rustdoc, javadoc and the other doc tools write them, each
    looked up in the project the symbol is written under (past a C# solution: see Owners.home)."""
    out = []
    for text in targets:
        own = text.startswith("#")
        macro = text.endswith("!")
        path, paren, rest = text.strip().rstrip("!").partition("(")
        params = signature_key(rest.rpartition(")")[0]) if paren else None
        parts = [p.strip("`") for p in _SEPARATORS.split(path.lstrip("#")) if p.strip("`")]
        if parts and parts[0] == "Self":
            own, parts = True, parts[1:]
        rooted = ""
        while len(parts) > 1 and parts[0] in _ROOTS:
            rooted, parts = rooted or parts[0], parts[1:]
        if parts:
            out.append(CommentLink(next(order), label, src, owners.home(src), text, tuple(parts), own, params,
                                   rooted, macro))
    return out


def _variants(link: CommentLink) -> list[CommentLink]:
    """The link once per path it is tried as, in order."""
    if not link.alts:
        return [link]
    return [replace(link, parts=p, alts=()) for p in link.alts]


# -- imports --------------------------------------------------------------------------------------------
# An ingestor that keeps a file's imports (Java, Go) stores them on its File node as `imports`: `"<local
# name>=<path as written>"` (`TypeToken=com.google.gson.reflect.TypeToken`, `json=encoding/json`), and
# `"*=<path>"` for a package imported whole (`*=java.util`).


@dataclass(frozen=True)
class _Imports:
    """One file's imports: local name -> the imported path's parts, and the paths imported whole."""

    named: dict[str, tuple[str, ...]]
    globs: tuple[tuple[str, ...], ...]


def _file_imports(writer: GraphWriter, schema: Schema, owners: Owners) -> dict[tuple[str, str], _Imports]:
    """The imports of every file whose ingestor stores them, by project and file path."""
    if "File" not in schema.labels:
        return {}
    out: dict[tuple[str, str], _Imports] = {}
    rows = writer.ro_query("MATCH (f:File) WHERE f.imports IS NOT NULL RETURN f.id, f.path, f.imports").result_set
    for fid, path, entries in rows:
        named: dict[str, tuple[str, ...]] = {}
        globs: list[tuple[str, ...]] = []
        for entry in entries or ():
            local, eq, target = str(entry).partition("=")
            parts = tuple(p for p in _SEPARATORS.split(target.strip()) if p) if eq else ()
            if not parts:
                continue
            if local == "*":
                globs.append(parts)
            else:
                named.setdefault(local, parts)
        for proj in owners.of(str(fid)):
            out[(proj, str(path))] = _Imports(named, tuple(globs))
    return out


# Languages whose import names the whole path of what it imports (javadoc's single-type import): a link
# through it is that path or a placeholder, never a shorter tail of it (`util.List` for `java.util.List`).
_WHOLE_PATH_IMPORTS = frozenset({"java"})


def _suffixes(parts: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The tails of a path with two parts or more: `a.b.C` -> `a.b.C`, `b.C`."""
    return [parts[i:] for i in range(len(parts) - 1)]


def _through_imports(links: list[CommentLink], files: dict[str, str],
                     imports: dict[tuple[str, str], _Imports]) -> list[CommentLink]:
    """Each link as its file's imports make it, the way the doc tools read one (javadoc's single-type and
    on-demand imports, go/doc's import names):

    - Its first name is imported (`TypeToken`, `json.Marshal`): it is tried as the imported path, the
      full path first and then shorter, down to two parts -- a graph may spell less of a Go import path
      than the import does (the module prefix). A Java import is the class's full name, so only that
      (_WHOLE_PATH_IMPORTS). Never as the bare name: the import says which `List` it is, and a project's
      own `List` is not `java.util.List`. What matches nothing keeps a placeholder named by the full path.
      A one-part path only renames: the scope rule then decides, as without it.
    - The packages a file imports whole are kept on the link, to break a tie the scope rule leaves."""
    out = []
    for link in links:
        if link.own_member:
            out.append(link)
            continue
        own = imports.get((link.proj, files.get(link.src, "")))
        alts: list[tuple[str, ...]] = []
        whole = False
        if own and not link.rooted and (imported := own.named.get(link.parts[0])):
            path = imported + link.parts[1:]
            whole = _language(link.src) in _WHOLE_PATH_IMPORTS
            alts = [path] if whole else (_suffixes(path) or [path])
        out.append(replace(link, alts=tuple(alts), globs=own.globs if own else (), exact=whole))
    return out


# -- candidates -----------------------------------------------------------------------------------------


def _named(link: CommentLink, symbols) -> list[Candidate]:
    """The symbols of the link's project with its name, in its exact case (every language with doc
    comments is case-sensitive: `{@link Number}` is not the constant `NUMBER`) -- the documented symbol
    included: a type's doc often names the type itself, and that link resolves to it (no edge for it).
    Only symbols of a language the link's language can name are candidates, and a written parameter list
    narrows them to the overloads it names at every scope searched."""
    found = [c for c in symbols.get(link.proj, {}).get(link.name.lower(), [])
             if c.name == link.name and (not link.macro or c.label == "Macro") and _may_link(link.src, c.id)]
    return _by_signature(found, link.params)


def _language(node_id: str) -> str:
    return node_id.split("://", 1)[0]


def _may_link(src: str, candidate: str) -> bool:
    """Whether a doc comment in `src` can name `candidate`: the same language, or one of the groups whose
    doc links reach each other's symbols (Kotlin and Java; Rust, which calls and links C, and C/C++)."""
    a, b = _language(src), _language(candidate)
    return a == b or any(a in group and b in group for group in _SHARED_DOC_LANGUAGES)


def _pool(link: CommentLink, symbols, containers: Containers,
          files: dict[str, str] | None) -> tuple[list[Candidate], str]:
    """The candidates a link can mean, and how they matched. `files` None = not loaded yet: a qualified
    link whose container chain matches nothing then returns every symbol of its name, for the path check."""
    found = _named(link, symbols)
    if link.own_member:
        # javadoc's order: the type itself, the types enclosing it, then its supertypes.
        owners = _member_owners(link, containers)
        pool = ([c for c in found if containers.parents.get(c.id, set()) & owners]
                or _enclosing(found, owners, containers))
        return (pool or _inherited(found, lambda sub_id, _name: sub_id in owners, containers)), "member"
    if link.exact:
        return _exact_pool(link, symbols, containers), "qualified"
    if len(link.parts) == 1:
        if link.src.split("://", 1)[0] in _MEMBER_NEEDS_PATH:
            found = [c for c in found if c.label not in _MEMBER_LINK_LABELS]
        if link.rooted == "crate":
            found = [c for c in found if any(containers.labels.get(p) == "Crate"
                                             for p in containers.parents.get(c.id, ()))]
        return outermost(found, containers), "scope"
    pool = [c for c in found if qualified_match(c, link.parts, containers)]
    if pool:
        return outermost(pool, containers), "qualified"
    # `Foo#bar` where `bar` is declared on a supertype of `Foo`.
    pool = _inherited(found, lambda _sub_id, name: same_name(name, link.parts[-2]), containers)
    if pool:
        return pool, "qualified"
    if files is None:
        return found, "qualified"
    if _language(link.src) in ("rust", "java"):
        # A Rust module or a Java package is a node, and its chain decides: a file in `memmem/` is not
        # therefore in the module `memmem`, nor `src/main/java/util/List.java` the JDK's `java.util.List`.
        return [], "qualified"
    # A module that is not a node of its own (a Go package dir) is still the path of the file that holds
    # the symbol: `json.Marshal` is a `Marshal` in `.../json/encode.go`.
    pool = [c for c in found if _path_qualified(c, link.parts, containers, files)]
    return outermost(pool, containers), "qualified"


def _member_owners(link: CommentLink, containers: Containers) -> set[str]:
    """The type a `#member` link's member belongs to: the documented symbol, or the type it is in."""
    return {link.src} if link.label in _TYPE_LABELS else containers.parents.get(link.src, set())


def _canonical(c: Candidate, containers: Containers) -> set[tuple[str, ...]]:
    """The whole path a type is written by, one per containment path: its package, each type enclosing it,
    then its own name (`com.acme.tools.Outer.Inner`). The stored qualified name spells the package and the
    own name only, so a nested type's enclosing types come from its containment. A type whose enclosing
    chain is unproven has no whole path that is known to be exact."""
    if c.id in containers.unproven:
        return set()
    stored = tuple(c.qualified.split(".")) if c.qualified else (c.name,)
    out = set()
    for enclosing in containers.enclosing.get(c.id) or {()}:
        whole = (*enclosing, c.name)
        out.add(stored if stored[-len(whole):] == whole else (*stored[:-1], *whole))
    return out


def _exact_type_ids(links: list[CommentLink], symbols) -> list[str]:
    """The types an exact link's path may name: the type it names, and the type its member is in."""
    ids: set[str] = set()
    for link in links:
        if link.exact:
            for name in link.parts[-2:]:
                ids.update(c.id for c in symbols.get(link.proj, {}).get(name.lower(), [])
                           if c.name == name and c.label in _TYPE_LABELS)
    return sorted(ids)


def _load_enclosing(writer: GraphWriter, schema: Schema, containers: Containers, ids: list[str]) -> None:
    """Fill `containers.enclosing` for these types: the types above each on a containment path, outermost first.
    Each path climbs one containment hop at a time, batched across all paths, so its length is the nesting
    depth and not the package depth. It ends at a package, module or project (the complete path), or at a
    type with no container (the default package). Any other container, a cycle, or the nesting limit leaves
    the type in `containers.unproven`: its tail (`Builder.Options` within `Legacy.Builder.Options`) names no
    exact type."""
    if not ids or not schema.has:
        return
    paths = [(tid, tid, (), frozenset({tid})) for tid in ids]  # (type, node reached, enclosing names inner-first, seen)
    for _ in range(_ENCLOSING_DEPTH):
        if not paths:
            break
        parents = _parents(writer, schema, sorted({node for _, node, _, _ in paths}))
        grown = []
        for tid, node, names, seen in paths:
            rows = parents.get(node, [])
            if not rows:
                containers.enclosing[tid].add(tuple(reversed(names)))
            for pid, name, labels in rows:
                if _TYPE_LABELS.intersection(labels):
                    if pid in seen:
                        containers.unproven.add(tid)
                    else:
                        grown.append((tid, pid, (*names, name), seen | {pid}))
                elif _PACKAGE_LABELS.intersection(labels):
                    containers.enclosing[tid].add(tuple(reversed(names)))
                else:
                    containers.unproven.add(tid)
        paths = grown
    containers.unproven.update(tid for tid, *_ in paths)


def _parents(writer: GraphWriter, schema: Schema, ids: list[str]) -> dict[str, list[tuple[str, str, set[str]]]]:
    """Each node's containment parents as (id, name, labels), read in batches."""
    out: dict[str, list[tuple[str, str, set[str]]]] = {}
    for i in range(0, len(ids), CHUNK):
        rows = writer.ro_query(
            f"MATCH (c) WHERE c.id IN $ids MATCH (p)-[:{schema.has}]->(c) "
            "RETURN c.id, p.id, coalesce(p.name, ''), labels(p)",
            {"ids": ids[i:i + CHUNK]},
        ).result_set
        for cid, pid, name, labels in rows:
            out.setdefault(str(cid), []).append((str(pid), str(name), set(labels)))
    return out


def _exact_owners(link: CommentLink, symbols, containers: Containers) -> list[Candidate]:
    """The type an exact link's member is declared in: the type whose whole path is the link's path without
    its last part."""
    if len(link.parts) < 2:
        return []
    owner, name = tuple(link.parts[:-1]), link.parts[-2]
    return [c for c in symbols.get(link.proj, {}).get(name.lower(), [])
            if c.name == name and c.label in _TYPE_LABELS and owner in _canonical(c, containers)
            and _may_link(link.src, c.id)]


def _exact_pool(link: CommentLink, symbols, containers: Containers) -> list[Candidate]:
    """A Java link through a single-type import names the imported type by its full name, or a member of
    that type or of one of its supertypes. The type is the one whose whole path (package, then enclosing
    types, then its name) is the link's path: a project's `util.List` or `shadow.java.util.List` is no
    `java.util.List`, a same-named `own.Child` is no `other.Child` whatever it inherits, and a nested
    `Outer.Inner` is no top-level `com.acme.tools.Inner`. Nothing else is searched: an empty pool keeps the
    placeholder."""
    found = _named(link, symbols)
    typed = [c for c in found if tuple(link.parts) in _canonical(c, containers)]
    if typed:
        return outermost(typed, containers)
    owners = {c.id for c in _exact_owners(link, symbols, containers)}
    if not owners:
        return []
    direct = [c for c in found if containers.parents.get(c.id, set()) & owners]
    return direct or _inherited(found, lambda sub_id, _name: sub_id in owners, containers)


def _enclosing(found: list[Candidate], owners: set[str], containers: Containers) -> list[Candidate]:
    """The candidates that are members of a type enclosing the link's own type, nearest first: an id
    spells its containment, so an enclosing type's id starts the nested type's."""
    depth = {}
    for c in found:
        for parent in containers.parents.get(c.id, ()):
            if containers.labels.get(parent) in _TYPE_LABELS and any(
                    o != parent and o.startswith(parent) and o[len(parent)] in _ID_BOUNDARY for o in owners):
                depth[c.id] = max(depth.get(c.id, 0), len(parent))
    nearest = max(depth.values(), default=None)
    return [c for c in found if depth.get(c.id) == nearest] if nearest is not None else []


def _inherited(found: list[Candidate], is_heir, containers: Containers) -> list[Candidate]:
    """The candidates declared on a supertype of the type the link names (`is_heir(id, name)` tells
    that type), nearest supertype first."""
    depth = {}
    for c in found:
        for parent in containers.parents.get(c.id, ()):
            hops = [d for sub_id, (name, d) in containers.heirs.get(parent, {}).items() if is_heir(sub_id, name)]
            if hops:
                depth[c.id] = min(hops + [depth.get(c.id, _INHERIT_DEPTH + 1)])
    nearest = min(depth.values(), default=None)
    return [c for c in found if depth.get(c.id) == nearest] if nearest is not None else []


def _supertype_ids(links: list[CommentLink], symbols, containers: Containers) -> list[str]:
    """The types whose heirs resolution reads: those declaring a member a link names when the type the
    link names declares none of that name (the member may be inherited)."""
    ids: set[str] = set()
    for link in links:
        if link.exact:
            owners = {c.id for c in _exact_owners(link, symbols, containers)}
            found = _named(link, symbols)
            if owners and not any(containers.parents.get(c.id, set()) & owners for c in found):
                ids.update(p for c in found for p in containers.parents.get(c.id, ()))
            continue
        if not (link.own_member or len(link.parts) > 1):
            continue
        found = _named(link, symbols)
        if link.own_member:
            owners = _member_owners(link, containers)
            direct = any(containers.parents.get(c.id, set()) & owners for c in found)
        else:
            direct = any(qualified_match(c, link.parts, containers) for c in found)
        if not direct:
            for c in found:
                ids.update(containers.parents.get(c.id, ()))
    return sorted(ids)


def _load_heirs(writer: GraphWriter, schema: Schema, containers: Containers, ids: list[str]) -> None:
    """Fill `containers.heirs` for these types."""
    present = "|".join(t for t in _INHERITS if t in schema.rel_types)
    if not ids or not present:
        return
    for i in range(0, len(ids), CHUNK):
        # Walk up from the types, found by id: a walk that starts at `s` starts at every node.
        rows = writer.ro_query(
            f"MATCH (t:{SHARED_NODE_LABEL}) WHERE t.id IN $ids "
            f"MATCH p = (t)<-[:{present}*1..{_INHERIT_DEPTH}]-(s) RETURN t.id, s.id, s.name, length(p)",
            {"ids": ids[i:i + CHUNK]},
        ).result_set
        for tid, sid, name, hops in rows:
            known = containers.heirs[str(tid)].get(str(sid))
            if known is None or hops < known[1]:
                containers.heirs[str(tid)][str(sid)] = (str(name or ""), int(hops))


# -- files ----------------------------------------------------------------------------------------------


def _file_ids(links: list[CommentLink], symbols, containers: Containers) -> list[str]:
    """Ids whose file resolution reads: candidates of a qualified link no container chain matches (the
    path check), and the documented symbol and candidates of a link that several symbols could mean (a
    candidate in the documented symbol's own file is nearer)."""
    ids: set[str] = set()
    for link in links:
        pool, _ = _pool(link, symbols, containers, None)
        if len(pool) > 1 or (pool and len(link.parts) > 1 and not link.own_member
                             and not any(qualified_match(c, link.parts, containers) for c in pool)):
            ids.add(link.src)
            ids.update(c.id for c in pool)
    return sorted(ids)


def symbol_files(writer: GraphWriter, schema: Schema, ids: list[str]) -> dict[str, str]:
    """The source file of each symbol: its own `file_path` (or `file`), the File that DEFINES it -- the
    first path in order when several do, as core.graph_queries places a node -- or the nearest container
    with one."""
    out: dict[str, str] = {}
    homeless: list[str] = []
    for i in range(0, len(ids), CHUNK):
        rows = writer.ro_query(
            f"MATCH (n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids "
            "OPTIONAL MATCH (f:File)-[:DEFINES]->(n) WITH n, min(f.path) AS defined_in "
            "RETURN n.id, coalesce(n.file_path, n.file, CASE WHEN n:File THEN n.path END, defined_in)",
            {"ids": ids[i:i + CHUNK]},
        ).result_set
        for nid, path in rows:
            if path:
                out[str(nid)] = str(path)
            else:
                homeless.append(str(nid))
    if homeless and schema.has:
        out.update(_container_files(writer, homeless, schema.has))
    return out


def _container_files(writer: GraphWriter, ids: list[str], has: str) -> dict[str, str]:
    """The file of each symbol that has none of its own (a Rust enum variant, a Go struct field): the
    nearest container up to `_CONTAINER_HOPS` levels up with a `file_path`, else the nearest one a File
    DEFINES. One level per query: a variable-length walk over every containment type, for every symbol,
    runs for minutes on a large graph."""
    ups: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)  # id -> containers, nearest first
    frontier = {i: {i} for i in ids}
    for _hop in range(_CONTAINER_HOPS):
        current = sorted({n for nodes in frontier.values() for n in nodes})
        if not current:
            break
        parents: dict[str, list[tuple[str, str | None, str | None]]] = defaultdict(list)
        for i in range(0, len(current), CHUNK):
            for child, parent, file_path, defined_in in writer.ro_query(
                f"MATCH (m:{SHARED_NODE_LABEL})-[:{has}]->(n:{SHARED_NODE_LABEL}) WHERE n.id IN $ids "
                "OPTIONAL MATCH (g:File)-[:DEFINES]->(m) RETURN n.id, m.id, m.file_path, min(g.path)",
                {"ids": current[i:i + CHUNK]},
            ).result_set:
                parents[str(child)].append((str(parent), file_path, defined_in))
        for sym, nodes in frontier.items():
            level = [p for n in sorted(nodes) for p in parents.get(n, ())]
            ups[sym] += [(file_path, defined_in) for _p, file_path, defined_in in level]
            frontier[sym] = {p for p, _f, _d in level}
    out: dict[str, str] = {}
    for sym, found in ups.items():
        path = next((f for f, _d in found if f), None) or next((d for _f, d in found if d), None)
        if path:
            out[sym] = str(path)
    return out


def _path_qualified(c: Candidate, parts: tuple[str, ...], containers: Containers, files: dict[str, str]) -> bool:
    """Whether `a.b.C` names the candidate when the trailing parts match its containers (or just its own
    name) and the leading ones are, in order, folders or the stem of its file."""
    path = files.get(c.id)
    if not path:
        return False
    segments = [seg.lower() for seg in posixpath.splitext(path)[0].split("/") if seg]
    for k in range(len(parts) - 1, 0, -1):
        tail, head = parts[-k:], [h.lower() for h in parts[:-k]]
        if k > 1 and not qualified_match(c, tail, containers):
            continue
        it = iter(segments)
        if all(h in it for h in head):  # a subsequence, in order
            return True
    return False


# -- resolution -----------------------------------------------------------------------------------------


def _resolve(link: CommentLink, symbols, containers: Containers,
             files: dict[str, str]) -> tuple[list[Candidate], str, int]:
    """The targets of one doc-comment link, how they matched, and how many distinct symbols they are.

    The doc tools resolve a link in the scope of its comment (javadoc: the class, enclosing classes, the
    package; rustdoc, Dokka, Documenter: the item's module; DocC and Sphinx: the current context, then
    outward). Here that scope is the documented symbol's place in the containment its id spells: of the
    candidates, the ones sharing the longest id path with it win -- its own members, then its module or
    package, its project -- and at equal depth one in the documented symbol's own file, then its folder.

    Where the file's imports decide the meaning (an ingestor that stores them), the link is tried as each
    path `_through_imports` gives, in order, and a package the file imports whole breaks a tie the scope
    rule leaves -- javadoc's order: the scope, then single-type imports, then on-demand ones."""
    for variant in _variants(link):
        pool, how = _pool(variant, symbols, containers, files)
        if pool:
            break
    else:
        return [], "placeholder", 0
    own_file = files.get(link.src)
    # Ranked from the documented symbol's place without its own signature, so another overload of it
    # (`toJson(Object)` linking `#toJson(Object, Type)`) ties with it instead of losing to it.
    anchor = _without_signature(link.src)
    # At equal depth the documented symbol's own file wins, then its folder: a Go package's doc is on the
    # File that holds it (`doc.go`), and the package is the folder.
    own_dir = posixpath.dirname(own_file) if own_file is not None else None
    rank = {c.id: (_shared_scope(anchor, c.id), own_file is not None and files.get(c.id) == own_file,
                   own_dir is not None and c.id in files and posixpath.dirname(files[c.id]) == own_dir)
            for c in pool}
    nearest = max(rank.values())
    targets = [c for c in pool if rank[c.id] == nearest]
    if link.globs and len(targets) > 1:
        targets = [c for c in targets if any(
            qualified_match(c, glob + variant.parts, containers) or
            _path_qualified(c, glob + variant.parts, containers, files) for glob in link.globs)] or targets
    targets = _by_signature(targets, link.params)
    targets, keys = symbol_keys(targets, containers)
    return targets, (how if len(keys) == 1 else "several"), len(keys)


def _without_signature(node_id: str) -> str:
    """A method id less its trailing parameter list (`...method.tojson(object)` -> `...method.tojson`)."""
    start = _signature_start(node_id)
    return node_id if start is None else node_id[:start]


def _signature_start(node_id: str) -> int | None:
    """Where the parameter list that ends `node_id` opens, or None when it ends in none."""
    if not node_id.endswith(")"):
        return None
    depth = 0
    for i in range(len(node_id) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(node_id[i], 0)
        if depth == 0:
            return i
    return None


def _by_signature(pool: list[Candidate], params: tuple[str, ...] | None) -> list[Candidate]:
    """The overloads a link's parameter list names: those whose id ends in the same parameter types. None
    when the link names no list or no candidate's id spells one, so the whole pool stays. A written list
    that no candidate matches names nothing, even when it is the only overload in view. A link written as
    a call (`expression()`) names a callable, not a same-named module or type."""
    if params is None:
        return pool
    signed = [(c, start) for c in pool if (start := _signature_start(c.id)) is not None]
    if not signed:
        return pool
    return [c for c, start in signed if signature_key(c.id[start + 1:-1]) == params]


def _shared_scope(a: str, b: str) -> int:
    """How much containment two ids share: the length of their common prefix, cut back to a step both
    end at (`p.class.foo` and `p.class.foobar` share `p.class`, not `p.class.foo`)."""
    n = len(os.path.commonprefix((a, b)))
    while n and not ((n == len(a) or a[n] in _ID_BOUNDARY) and (n == len(b) or b[n] in _ID_BOUNDARY)):
        n -= 1
    return n
