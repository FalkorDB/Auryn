"""Which workspaces of a JavaScript monorepo a lockfile change affects.

A change to `yarn.lock` (Yarn 2+), `package-lock.json` (npm 7+) or `pnpm-lock.yaml` (v6+) moves
some third-party packages to other versions. The lockfile also records, for each installed
package and each of the repository's own workspaces, which installed package each of its
dependencies resolves to. Both sides are read as a graph: a node per installed package (its
identity: version, integrity) or workspace, an edge per dependency to the node it resolves to. A
node changed when its identity or any of its edges did (a dependency now resolving to another
installed version, though both versions are still installed); every workspace reaching a changed
node through installed packages, on either side, is affected. A workspace using another
workspace is not followed: the code it runs there is in the coverage, which selects its tests. `test_impact.select_tests` then runs their tests,
and the tests that run their code, instead of the whole suite.

`affected_workspaces` answers None when it can't tell -- an unknown lockfile or format (Yarn 1,
npm's lockfileVersion 1 and pnpm's 5.x record no usable workspace graph), a file with no
workspaces, or one it can't read -- and the caller runs everything, as for any other build file at
the top of the repository (a nested lockfile: every test under its folder). A change reaching the
lockfile's root workspace (shared tooling: jest, typescript, babel) is reported as "", which does
the same.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass, field

LOCKFILES = ("yarn.lock", "package-lock.json", "pnpm-lock.yaml")


@dataclass
class LockGraph:
    ident: dict[str, str] = field(default_factory=dict)                         # node -> its identity
    # node -> (dependency name, node it resolves to): the name too, so two aliases swapping their
    # pins is a change
    deps: dict[str, set[tuple[str, str]]] = field(default_factory=lambda: defaultdict(set))
    workspaces: dict[str, str] = field(default_factory=dict)                    # node -> folder ("" = root)


def _ws(folder: str) -> str:
    folder = posixpath.normpath(folder.strip().strip("/") or ".")
    return "ws:" + ("" if folder == "." else folder)


def _add_ws(g: LockGraph, folder: str) -> str:
    node = _ws(folder)
    g.workspaces[node] = node[3:]
    g.ident.setdefault(node, "workspace")
    return node


def _unquote(s: str) -> str:
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"" else s


# -- Yarn 2+ ---------------------------------------------------------------------------------

def _yarn_berry(text: str) -> LockGraph | None:
    if not re.search(r"^__metadata:", text, re.M):  # Yarn 1 has none, and records no workspaces
        return None
    entries: list[dict] = []
    cur = None
    section = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if indent == 0:
            key = body[:-1] if body.endswith(":") else body
            cur = None if key.startswith("__metadata") else {
                "descriptors": [_unquote(d) for d in _unquote(key).split(",")], "deps": {}, "info": []}
            if cur is not None:
                entries.append(cur)
            section = None
        elif cur is None:
            continue
        elif indent == 2:
            section = body[:-1] if body.endswith(":") and " " not in body else None
            if body.startswith(("resolution:", "checksum:", "version:")):
                k, v = body.split(":", 1)
                cur["info"].append(f"{k}={_unquote(v)}")
                if k == "resolution":
                    cur["resolution"] = _unquote(v)
        elif indent == 4 and section in ("dependencies", "optionalDependencies", "peerDependencies"):
            name, _, rng = body.partition(":")
            if section == "peerDependencies":  # Yarn installs the regular one when no ancestor has it
                cur["deps"].setdefault(_unquote(name), _unquote(rng))
            else:
                cur["deps"][_unquote(name)] = _unquote(rng)
    g = LockGraph()
    by_descriptor: dict[str, str] = {}
    ws_by_name: dict[str, str] = {}  # `b: "workspace:^"` names a workspace by its package name
    for e in entries:
        res = e.get("resolution") or e["descriptors"][0]
        m = re.search(r"@workspace:(.*)$", res)
        node = _add_ws(g, m.group(1)) if m else "pkg:" + res
        if not m:
            g.ident[node] = " ".join(sorted(e["info"]))
        e["node"] = node
        for d in e["descriptors"]:
            by_descriptor[d] = node
            if m:
                ws_by_name[d[:d.find("@", 1)] if d.find("@", 1) > 0 else d] = node
    for e in entries:
        for name, rng in e["deps"].items():
            # a peer dependency is the consumer's choice: it may have no entry of its own
            target = by_descriptor.get(f"{name}@{rng}") or by_descriptor.get(f"{name}@npm:{rng}") or (
                ws_by_name.get(name) if rng.startswith("workspace:") else None)
            g.deps[e["node"]].add((name, target or f"unresolved:{name}@{rng}"))
    return g if g.workspaces else None


# -- npm 7+ -----------------------------------------------------------------------------------

def _npm(text: str) -> LockGraph | None:
    data = json.loads(text)
    pkgs = data.get("packages")
    if not isinstance(pkgs, dict) or not pkgs:  # lockfileVersion 1 has no workspaces
        return None
    g = LockGraph()

    def locate(where: str, name: str) -> str | None:
        """Node's resolution: <where>/node_modules/<name>, then each enclosing node_modules."""
        base = where
        while True:
            cand = (base + "/" if base else "") + "node_modules/" + name
            if cand in pkgs:
                return cand
            if not base:
                return None
            i = base.rfind("/node_modules/")
            base = base[:i] if i >= 0 else ""

    def node_of(key: str) -> str:
        e = pkgs.get(key) or {}
        if e.get("link") and isinstance(e.get("resolved"), str):  # a workspace linked into node_modules
            return _ws(e["resolved"])
        return _ws(key) if "node_modules/" not in key else "pkg:" + key

    for key, e in pkgs.items():
        if not isinstance(e, dict) or e.get("link"):
            continue
        node = node_of(key)
        if node.startswith("ws:"):
            _add_ws(g, key)
        else:
            g.ident[node] = f"{e.get('version')} {e.get('resolved')} {e.get('integrity')}"
        secs = ["dependencies", "optionalDependencies", "peerDependencies"]
        if node.startswith("ws:"):  # a workspace's devDependencies are installed (its test tooling)
            secs.append("devDependencies")
        for sec in secs:
            for name in (e.get(sec) or {}):
                loc = locate(key, name)
                g.deps[node].add((name, node_of(loc) if loc else f"unresolved:{name}"))
    return g if g.workspaces else None


# -- pnpm v6+ ---------------------------------------------------------------------------------

# A line the scanner below can read: `key:`, `key: value` or `- item`, a value that opens a
# flow collection (`[`, `{`) closing on the same line.
_PNPM_LINE = re.compile(r"^ *(- .*|-|[^\s#][^:]*:( .*)?)$")


def _pnpm_readable(line: str) -> bool:
    if not _PNPM_LINE.match(line):
        return False
    value = line.split(":", 1)[1].strip() if ":" in line and not line.lstrip().startswith("-") else ""
    return not ((value.startswith("[") and not value.endswith("]"))
                or (value.startswith("{") and not value.endswith("}")))


def _pnpm(text: str) -> LockGraph | None:
    m = re.search(r"^lockfileVersion:\s*['\"]?(\d+)", text, re.M)
    if not m or int(m.group(1)) < 6:
        return None  # 5.x keys packages as /name/version, a layout not read here
    g = LockGraph()
    top = node = section = dep = None
    importer = None
    # A package is keyed with its peers and patch, `foo@1.0.0(react@18.2.0)(patch_hash=...)`: two
    # such snapshots of one version are two nodes. Its resolution and integrity are the version's
    # (v9 records them under `packages:` without the qualifiers).
    info: dict[str, list[str]] = defaultdict(list)  # version key -> resolution, integrity...

    def target(name: str, version: str, here: str | None) -> str:
        v = _unquote(version)
        if v.startswith("link:"):  # another workspace
            return _ws(posixpath.join(here or "", v[5:]))
        v = v[4:] if v.startswith("npm:") else v
        v = v.lstrip("/")  # v6-v8 write an alias as `/is-odd@3.0.1`, as they key packages
        if "@" in v.split("(")[0].lstrip("@"):  # an alias: `colour: chalk@5.0.0`
            return "pkg:" + v
        return f"pkg:{name}@{v}"

    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not _pnpm_readable(line):
            return None  # syntax this scanner doesn't follow: don't trust a partial graph
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if indent == 0:
            top, node, section, dep, importer = body.rstrip(":"), None, None, None, None
            continue
        if top == "importers":
            if indent == 2:
                importer = _unquote(body.rstrip(":"))
                node = _add_ws(g, importer)
            elif indent == 4:
                section = body.rstrip(":")
            elif indent == 6 and node and section in ("dependencies", "devDependencies", "optionalDependencies"):
                name, _, rest = body.partition(":")
                dep = _unquote(name)
                if rest.strip():  # inline `name: version` (an older v6 layout)
                    g.deps[node].add((dep, target(dep, rest, importer)))
            elif indent == 8 and node and dep and body.startswith("version:"):
                g.deps[node].add((dep, target(dep, body.split(":", 1)[1], importer)))
        elif top in ("packages", "snapshots"):
            if indent == 2:
                key = _unquote(body.rstrip(":").split(":")[0] if body.endswith("{}") else body.rstrip(":"))
                key = key.lstrip("/")
                node = "pkg:" + key
                g.ident.setdefault(node, "")
                section = None
            elif indent == 4:
                section = body.rstrip(":") if body.endswith(":") else None
                if body.startswith(("resolution:", "integrity:", "version:")) and node:
                    info[node.split("(")[0]].append(body)
            elif indent == 6 and node and section in ("dependencies", "optionalDependencies"):
                name, _, ver = body.partition(":")
                g.deps[node].add((_unquote(name), target(_unquote(name), ver, None)))
    for n in g.ident:
        if n.startswith("pkg:"):
            g.ident[n] = " ".join(sorted(info.get(n.split("(")[0], ())))
    return g if g.workspaces else None


_PARSERS = {"yarn.lock": _yarn_berry, "package-lock.json": _npm, "pnpm-lock.yaml": _pnpm}


def parse(path: str, text: str | None) -> LockGraph | None:
    parser = _PARSERS.get(os.path.basename(path))
    if parser is None or text is None:
        return None
    try:
        return parser(text)
    except (ValueError, KeyError, AttributeError, TypeError, IndexError):
        return None


def _affected(a: LockGraph, b: LockGraph) -> set[str]:
    """The nodes whose identity or resolved dependencies changed, and every node reaching one of
    them through installed packages, on either side (workspaces included, not gone through)."""
    nodes = set(a.ident) | set(b.ident) | set(a.deps) | set(b.deps)
    changed = {n for n in nodes
               if a.ident.get(n) != b.ident.get(n) or a.deps.get(n, set()) != b.deps.get(n, set())}
    users: dict[str, set[str]] = defaultdict(set)  # node -> the nodes resolving to it, either side
    for g in (a, b):
        for n, edges in g.deps.items():
            for _name, t in edges:
                users[t].add(n)
    # up through installed packages only: a workspace using an affected workspace runs its code,
    # which coverage already ties to that workspace's tests (and the root would otherwise be
    # reached from every workspace it lists)
    seen, todo = set(changed), [n for n in changed if not n.startswith("ws:")]
    while todo:
        for user in users.get(todo.pop(), ()):
            if user not in seen:
                seen.add(user)
                if not user.startswith("ws:"):
                    todo.append(user)
    return seen


def affected_workspaces(path: str, old: str | None, new: str | None) -> set[str] | None:
    """The folders (relative to the lockfile's folder; "" its root) of the workspaces that reach,
    on either side, an installed package whose identity or resolved dependencies changed -- or
    whose own dependencies resolve differently. None: can't tell."""
    a, b = parse(path, old), parse(path, new)
    if a is None or b is None:
        return None
    folders = {**a.workspaces, **b.workspaces}
    return {folders[n] for n in _affected(a, b) if n in folders}


def affected_dependencies(path: str, old: str | None, new: str | None) -> dict[str, set[str]] | None:
    """For each affected workspace (as `affected_workspaces`), the names of its own dependencies
    that moved: added, removed, resolving to another installed package (or workspace), or to one
    whose identity or dependencies (at any depth) changed -- not a workspace whose own dependencies
    did (its code is the repository's, its tests are found through coverage). None: can't tell."""
    a, b = parse(path, old), parse(path, new)
    if a is None or b is None:
        return None
    seen = _affected(a, b)
    folders = {**a.workspaces, **b.workspaces}
    out: dict[str, set[str]] = {}
    for ws in seen & set(folders):
        before, after = a.deps.get(ws, set()), b.deps.get(ws, set())
        out[folders[ws]] = {name for name, _t in before ^ after} | {
            name for name, t in before | after if t in seen and not t.startswith("ws:")}
    return out
