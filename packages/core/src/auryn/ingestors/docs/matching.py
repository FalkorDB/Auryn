"""What the `docs` stitch's two halves share (ADR 0009): the code symbols a name can mean, the containers
above them, how a written name matches a stored one, which project owns a code id, and the MENTIONS edge.

The names documents write (stitch.py) and the links doc comments make (doc_links.py) resolve against the
same finished code graph, read the same way: a symbol's `name`, its stored `qualified_name` or
`dotted_path`, and the `HAS_*` edges above it -- what every ingestor writes, whatever it calls its
containers."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core.graph_client import SHARED_NODE_LABEL, GraphWriter, semantic_label
from auryn.core.graph_model import GraphEdge
from auryn.ingestors.docs.ids import ID_PREFIX

PROVENANCE = "docs-stitch"
# A name several symbols share links to each of them (`resolution: several`, with the count), up to this
# many. Past it the name is too generic to mean anything here (`app`, `get`) and keeps a placeholder.
MAX_LINKED_CANDIDATES = 20

# Symbols a name can mean, bare or qualified.
SYMBOL_LABELS = (
    "Function", "Method", "Class", "Interface", "Struct", "Enum", "Trait", "Record", "Union",
    "TypeAlias", "Delegate", "Procedure", "AbstractType", "PrimitiveType",
)
# A preprocessor macro (C, C++): named like any symbol, and the only target of a doc link written `x!`.
MACRO_LABELS = ("Macro",)
# Containers, matched by qualified (dotted) name only: a bare `http` or `core` is a word, not a module.
CONTAINER_LABELS = ("Module", "Package", "Namespace")
# Members of a type, matched by qualified name only (`Route.name`, `request.form`): a bare `name` is a word.
MEMBER_LABELS = ("Field", "Property", "EnumMember")
# Constants: a member when qualified (`Config.DEFAULT`); bare, only an exported one -- a Go package-level
# `BestEffortFIFO` or feature gate, a Python `MAX_RETRIES` -- not an unexported `nominalQuota` flag name.
CONST_LABELS = ("Const",)
# Scopes rather than symbols: a walk down from a file must not pass through one (a Go/Rust/Java file
# DEFINES its package, and the package HAS_FUNCTION every function of every file in it), and a symbol
# under a same-named one is a symbol of its own (`outermost`).
SCOPE_LABELS = ("Package", "Module", "Crate", "Namespace", "Project", "File")
# How many ids one query reads.
CHUNK = 500

_HAS_TYPE = re.compile(r"^HAS_\w+$")
_QUALIFIER_SEPARATORS = ("::", "->", "#", "\\", "/")


@dataclass(frozen=True)
class Schema:
    """The graph's labels and relationship types, read once per stitch run. `has` is the `HAS_*` types as
    one pattern (`HAS_FUNCTION|HAS_METHOD|...`), "" when there are none."""

    labels: frozenset[str]
    rel_types: frozenset[str]
    has: str


def read_schema(writer: GraphWriter) -> Schema:
    """The labels and relationship types the graph holds."""
    labels = frozenset(str(r[0]) for r in writer.ro_query("CALL db.labels()").result_set)
    rel_types = frozenset(str(r[0]) for r in writer.ro_query("CALL db.relationshipTypes()").result_set)
    return Schema(labels, rel_types, "|".join(sorted(t for t in rel_types if _HAS_TYPE.match(t))))


def project_of(node_id: str) -> str:
    """The `<project>` of a `<scheme>://<project>/...` id, or "" if unparseable."""
    if "://" not in node_id:
        return ""
    return node_id.split("://", 1)[1].split("/", 1)[0]


def _continues(node_id: str, prefix: str) -> bool:
    """Whether `node_id` is `prefix` or continues it at a `/` or `.` boundary."""
    return node_id == prefix or node_id.startswith((prefix + "/", prefix + "."))


@dataclass(frozen=True)
class Owners:
    """Which of the stitched projects own a code id: the id continues `<scheme>://<project>` at a `/` or a
    `.` boundary, as in core.graph_client._owned_by (a C++ global function is `cpp://demo.func.f()`, not
    `cpp://demo/...`), and no project nested under that one owns it. `Acme.Core.Tests` continues
    `Acme.Core` at a `.`, and only its Project node tells the two apart -- the correction
    core.graph_client.GraphWriter._nested_projects makes for a sync. A C# project indexed under a
    solution is `csharp://<solution>/<project>/...`: its project is the part after the solution."""

    projects: frozenset[str]
    nested: dict[str, tuple[str, ...]]  # project -> the ids of the Project nodes nested under it
    solutions: frozenset[str] = frozenset()  # the ids of the Solution nodes (`csharp://Acme`)

    def of(self, node_id: str) -> list[str]:
        """The projects that own `node_id`."""
        part = _past_solution(node_id, self.solutions)
        return [p for p in self.projects
                if _continues(part, p) and not any(_continues(node_id, n) for n in self.nested.get(p, ()))]

    def home(self, node_id: str) -> str:
        """The project a code id is written under, as project_of reads it, past its solution: `demo` for
        `csharp://Shop/demo/...`."""
        return _past_solution(node_id, self.solutions).split("/", 1)[0]


def _past_solution(node_id: str, solutions: frozenset[str]) -> str:
    """The id after its `<scheme>://`, and after its solution when it is under one (`csharp://Shop/demo/x`
    -> `demo/x`)."""
    scheme, sep, rest = node_id.partition("://")
    if not sep:
        return ""
    first, _, under = rest.partition("/")
    return under if under and f"{scheme}://{first}" in solutions else rest


def read_owners(writer: GraphWriter, schema: Schema, projects: set[str], code_ids=()) -> Owners:
    """The owners of code ids among `projects` and the projects `code_ids` are written under, with the
    Project nodes nested under each read once. A project is nested under another by its name past its
    solution: `csharp://Shop/Shop` is project Shop itself, `csharp://Shop/Shop.Tests` is nested under it."""
    solutions: frozenset[str] = frozenset()
    if "Solution" in schema.labels:
        solutions = frozenset(str(r[0]) for r in writer.ro_query("MATCH (s:Solution) RETURN s.id").result_set)
    projects = set(projects) | {_past_solution(i, solutions).split("/", 1)[0] for i in code_ids}
    ids: list[str] = []
    if "Project" in schema.labels:
        ids = [str(r[0]) for r in writer.ro_query("MATCH (p:Project) RETURN p.id").result_set]
    nested = {p: tuple(i for i in ids if (part := _past_solution(i, solutions)) != p and _continues(part, p))
              for p in projects}
    return Owners(frozenset(projects), nested, solutions)


@dataclass(frozen=True)
class Candidate:
    """A code symbol a name may mean."""

    label: str
    id: str
    name: str
    qualified: str  # the stored qualified name in dotted form; "" when the ingestor stores none


@dataclass
class Containers:
    """What contains each candidate: its direct `HAS_*` parents and, for qualified names, every chain
    of container names above it (outermost first, ending with its own name)."""

    parents: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    chains: dict[str, list[tuple[str, ...]]] = field(default_factory=lambda: defaultdict(list))
    # A type -> each type that inherits from it (filled by doc_links, any depth): its id -> (name, depth).
    heirs: dict[str, dict[str, tuple[str, int]]] = field(default_factory=lambda: defaultdict(dict))
    # A type -> the names of the types enclosing it, outermost first, one tuple per containment path (filled
    # by doc_links for the types a whole-path import names).
    enclosing: dict[str, set[tuple[str, ...]]] = field(default_factory=lambda: defaultdict(set))
    # The types whose enclosing chain stopped short of a package (another container, a cycle, the depth limit).
    unproven: set[str] = field(default_factory=set)
    labels: dict[str, str] = field(default_factory=dict)  # each container's label
    # The chains that start at a code container, not at the project node: the project carries the repo's
    # name, which may be a package's too (a `pydantic` repo above its `pydantic_core` package).
    code_chains: dict[str, list[tuple[str, ...]]] = field(default_factory=lambda: defaultdict(list))


def read_symbols(writer: GraphWriter, schema: Schema, owners: Owners,
                 names: set[str]) -> dict[str, dict[str, list[Candidate]]]:
    """Project -> lowercased name -> the symbols carrying it. Placeholders (`resolved: false`, `extern://`)
    are not code of the project and never match."""
    out: dict[str, dict[str, list[Candidate]]] = defaultdict(lambda: defaultdict(list))
    labels = [label for label in (*SYMBOL_LABELS, *MACRO_LABELS, *CONTAINER_LABELS, *MEMBER_LABELS, *CONST_LABELS)
              if label in schema.labels]
    if not names or not labels:
        return out
    rows = writer.ro_query(
        by_label(labels, "MATCH (n:{label}) WHERE n.name IN $names AND NOT n.id STARTS WITH 'extern://' "
                         "AND NOT n.id STARTS WITH $docs_prefix AND coalesce(n.resolved, true) <> false "
                         "RETURN '{label}' AS label, n.id AS id, n.name AS name, "
                         "coalesce(n.qualified_name, n.dotted_path) AS qualified"),
        {"names": sorted(names), "docs_prefix": ID_PREFIX},
    ).result_set
    for label, nid, name, qname in rows:
        cand = Candidate(str(label), str(nid), str(name), normalize_qualified(str(qname or "")))
        for proj in owners.of(cand.id):
            out[proj][cand.name.lower()].append(cand)
    return out


def by_label(labels: list[str], branch: str) -> str:
    """One query that runs `branch` (a query with a `{label}` slot) for each label in turn, so a lookup
    over many labels is one round trip, each branch still on its own label's index."""
    return " UNION ALL ".join(branch.format(label=label) for label in labels)


def read_containers(writer: GraphWriter, schema: Schema, ids: list[str]) -> Containers:
    """The `HAS_*` containers above each candidate, up to three levels (enough for `pkg.Type.method`)."""
    out = Containers()
    unique = sorted(set(ids))
    if not unique or not schema.has:
        return out
    for i in range(0, len(unique), CHUNK):
        # Name the `HAS_*` types in the pattern: an untyped walk expands every edge into a symbol (CALLS,
        # MENTIONS) three hops deep before filtering.
        rows = writer.ro_query(
            f"MATCH pt = (a)-[:{schema.has}*1..3]->(n:Entity) WHERE n.id IN $ids "
            "RETURN n.id, [x IN nodes(pt) | x.id], [x IN nodes(pt) | coalesce(x.name, '')], "
            f"{semantic_label('a')}",
            {"ids": unique[i:i + CHUNK]},
        ).result_set
        for nid, chain_ids, chain_names, top_label in rows:
            out.parents[str(nid)].add(str(chain_ids[-2]))
            out.chains[str(nid)].append(tuple(str(n) for n in chain_names))
            out.labels[str(chain_ids[0])] = str(top_label or "")
            if top_label != "Project":
                out.code_chains[str(nid)].append(tuple(str(n) for n in chain_names))
    return out


def normalize_qualified(qname: str) -> str:
    """A qualified name in the code spans' dotted form: separators folded to `.`, any trailing
    parameter list dropped (`ns::Foo::bar(int)` -> `ns.Foo.bar`)."""
    if "(" in qname:
        qname = qname[: qname.index("(")]
    for sep in _QUALIFIER_SEPARATORS:
        qname = qname.replace(sep, ".")
    return qname.strip(".")


def same_name(stored: str, written: str) -> bool:
    """Whether a name written in a document is the stored name: exactly, or in any case when the name is
    stored in upper case (PL/SQL and SQL fold identifiers that way). A lower-case `merge` method is not
    the `MERGE` a document names."""
    return stored == written or (stored.isupper() and stored.lower() == written.lower())


def _ends_with(names: tuple[str, ...] | list[str], parts: tuple[str, ...]) -> bool:
    return len(names) >= len(parts) and all(same_name(s, w) for s, w in zip(names[-len(parts):], parts))


def qualified_match(c: Candidate, parts: tuple[str, ...], containers: Containers) -> bool:
    """Whether `a.b.c` names this candidate: its stored qualified name ends with it, or a chain of the
    containers above it does (`Ledger.post` -> a `post` under a node named `Ledger`)."""
    if c.qualified and _ends_with(c.qualified.split("."), parts):
        return True
    return any(_ends_with(chain, parts) for chain in containers.chains.get(c.id, ()))


def outermost(pool: list[Candidate], containers: Containers) -> list[Candidate]:
    """The pool less the candidates nested in another candidate of the same name: `{@link Gson}` is the
    class, not its constructor `Gson()`; a Julia method is its function. (`#Gson()` asks for the member,
    and its pool holds only members.) A module or package is not such a parent: a Rust function
    `expression` in the module `expression` is a symbol of its own."""
    ids = {c.id for c in pool if c.label not in SCOPE_LABELS}
    return [c for c in pool if not containers.parents.get(c.id, set()) & ids]


def symbol_keys(pool: list[Candidate], containers: Containers) -> tuple[list[Candidate], set]:
    """The candidates left once nested ones are folded into their parent (a Julia method under its
    function is that function), and one key per distinct symbol: candidates sharing a qualified name, or
    a name under the same container, are overloads of one symbol."""
    pool = outermost(pool, containers)
    return pool, {c.qualified or (frozenset(containers.parents.get(c.id, ())), c.name) for c in pool}


def edge(label: str, did: str, target: tuple[str, str], via: str, how: str, text: str,
         candidates: int | None = None) -> GraphEdge:
    """A MENTIONS edge of the stitch's layer, from a document, section or documented symbol to a target."""
    props = {"provenance": PROVENANCE, "via": via, "resolution": how, "text": text}
    if candidates is not None:
        props["candidates"] = candidates
    return GraphEdge("MENTIONS", label, {"id": did}, target[0], {"id": target[1]}, props)


# How far up a symbol with no file of its own looks for one (a field -> its struct -> its file).
_CONTAINER_HOPS = 3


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
