"""Which workspaces of a JavaScript monorepo a lockfile change affects.

A change to `yarn.lock` (Yarn 2+), `package-lock.json` (npm 7+) or `pnpm-lock.yaml` moves some
third-party packages to other versions. The lockfile also records who depends on what, down to
the repository's own workspaces: following those edges back from the packages that changed gives
the workspaces whose code now runs other dependency code. `test_impact.select_tests` then runs
their tests, and the tests that run their code, instead of the whole suite.

`affected_workspaces` answers None when it can't tell -- an unknown lockfile or format (Yarn 1
records no workspaces), or one it can't read -- and the caller runs everything, as for any other
build file at the top of the repository. A change that reaches the root workspace (shared tooling:
jest, typescript, babel) is reported as "", which runs everything too.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field

LOCKFILES = ("yarn.lock", "package-lock.json", "pnpm-lock.yaml")


@dataclass
class LockGraph:
    versions: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # package -> what it resolved to
    deps: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))      # node -> package names it uses
    workspaces: dict[str, str] = field(default_factory=dict)                         # node -> folder ("" = root)


def _name(descriptor: str) -> str:
    """`@scope/pkg@npm:^1.2` / `pkg@^1.2` -> the package's name."""
    d = descriptor.strip().strip('"')
    i = d.find("@", 1)
    return d[:i] if i > 0 else d


def _yarn_berry(text: str) -> LockGraph | None:
    if "__metadata:" not in text:  # Yarn 1 has none, and records no workspaces
        return None
    g = LockGraph()
    node = section = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            key = line.rstrip(":")
            node = None if key.startswith("__metadata") else _name(key.split(",")[0])
            section = None
            continue
        if node is None:
            continue
        body = line.strip()
        if indent == 2:
            section = body[:-1] if body.endswith(":") and " " not in body else None
            if body.startswith("resolution:"):
                res = body.split(":", 1)[1].strip().strip('"')
                m = re.search(r"@workspace:(.*)$", res)
                if m:
                    ws = "ws:" + m.group(1)
                    g.workspaces[ws] = "" if m.group(1) in (".", "") else m.group(1).strip("/")
                    g.deps[ws] |= g.deps.pop(node, set())
                    node = ws
                else:
                    g.versions[node].add(res)
            elif body.startswith("checksum:"):
                g.versions[node].add(body)
        elif indent == 4 and section in ("dependencies", "optionalDependencies"):
            g.deps[node].add(_name(body.split(":", 1)[0]))
    return g


def _npm(text: str) -> LockGraph | None:
    data = json.loads(text)
    pkgs = data.get("packages")
    if not isinstance(pkgs, dict):  # lockfileVersion 1 has no workspaces
        return None
    g = LockGraph()
    for key, e in pkgs.items():
        if not isinstance(e, dict):
            continue
        if "node_modules/" not in key:  # "" the root, else a workspace folder
            node = "ws:" + key
            g.workspaces[node] = key.strip("/")
        else:
            node = key.rsplit("node_modules/", 1)[1]
            if e.get("link"):  # a workspace linked into node_modules: its own entry carries it
                continue
            g.versions[node].add(f"{e.get('version')} {e.get('resolved')} {e.get('integrity')}")
        # a workspace's devDependencies are installed (its test tooling); a package's are not
        for sec in ("dependencies", "optionalDependencies") + (("devDependencies",) if node.startswith("ws:") else ()):
            g.deps[node] |= set((e.get(sec) or {}).keys())
    return g


def _pnpm(text: str) -> LockGraph | None:
    g = LockGraph()
    top = node = section = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if indent == 0:
            top, node, section = body.rstrip(":"), None, None
            continue
        if top == "importers":
            if indent == 2:
                folder = body.rstrip(":").strip("'\"")
                node = "ws:" + folder
                g.workspaces[node] = "" if folder == "." else folder.strip("/")
            elif indent == 4:
                section = body.rstrip(":")
            elif indent == 6 and node and section in ("dependencies", "devDependencies", "optionalDependencies"):
                g.deps[node].add(body.rstrip(":").strip("'\""))
        elif top in ("packages", "snapshots"):
            if indent == 2:
                key = body.rstrip(":").strip("'\"").lstrip("/")
                node = _name(key.split("(")[0])
                g.versions[node].add(key)
                section = None
            elif indent == 4:
                section = body.rstrip(":") if body.endswith(":") else None
                if body.startswith(("resolution:", "integrity:")) and node:
                    g.versions[node].add(body)
            elif indent == 6 and node and section in ("dependencies", "optionalDependencies"):
                g.deps[node].add(body.split(":", 1)[0].strip("'\""))
    return g if g.workspaces else None


_PARSERS = {"yarn.lock": _yarn_berry, "package-lock.json": _npm, "pnpm-lock.yaml": _pnpm}


def parse(path: str, text: str | None) -> LockGraph | None:
    parser = _PARSERS.get(os.path.basename(path))
    if parser is None or text is None:
        return None
    try:
        return parser(text)
    except (ValueError, KeyError, AttributeError, TypeError):
        return None


def affected_workspaces(path: str, old: str | None, new: str | None) -> set[str] | None:
    """The folders (relative to the lockfile's folder; "" its root) of the workspaces whose
    dependencies, direct or not, resolve differently now -- or whose own dependency list changed.
    None: can't tell."""
    a, b = parse(path, old), parse(path, new)
    if a is None or b is None:
        return None
    changed = {n for n in set(a.versions) | set(b.versions) if a.versions.get(n) != b.versions.get(n)}
    out = {b.workspaces.get(ws, a.workspaces.get(ws)) for ws in set(a.workspaces) | set(b.workspaces)
           if a.deps.get(ws, set()) != b.deps.get(ws, set())}
    users: dict[str, set[str]] = defaultdict(set)  # package -> the nodes that use it
    for g in (a, b):
        for node, names in g.deps.items():
            for n in names:
                users[n].add(node)
    seen, todo = set(changed), list(changed)
    while todo:
        for user in users.get(todo.pop(), ()):
            if user in seen:
                continue
            seen.add(user)
            if user.startswith("ws:"):
                out.add(b.workspaces.get(user, a.workspaces.get(user)))
            else:
                todo.append(user)
    return {w for w in out if w is not None}
