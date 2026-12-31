"""What a Python file new in a change can reach: the files that load it, by their own text.

No test has run a new file, and the graph may not say who imports it: `from pkg import mod` points at the
package, not the module. It used to stand for every test. But nothing loaded the file before the change, so
what it does to an existing test goes through a file that loads it now: one importing it, or naming it in a
string (`import_module("pkg.mod")`, a patch, a plugin list), and those loading that one, all the way up.
Read from the text of every Python file, so an import the graph couldn't place counts too; a word in a
docstring that looks like an import counts as one (a few tests too many, never too few).

`None` stands for "can't tell", and the caller falls back to what it did before: the file is one that tools
or the interpreter load by its place (`conftest.py`, `__init__.py`), its package's modules are listed and
loaded (`pkgutil`), or a config names it or a file loading it as a plugin (an entry point, pytest's `-p`)."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping

# loaded by their place or name, by the interpreter, a runner or a build
_BY_PLACE = {"__init__.py", "__main__.py", "conftest.py", "sitecustomize.py", "usercustomize.py", "setup.py",
             "noxfile.py", "hatch_build.py", "build.py", "fabfile.py", "tasks.py", "dodo.py", "pavement.py", "manage.py"}
_IMPORT = re.compile(
    r"^[ \t]*(?:\S[^\n]*[:;][ \t]*)?(?:"  # (`try: import x`, `a = 1; import x`)
    r"from[ \t]+(?P<where>\.*[ \t]*[\w.]*)[ \t]+import[ \t]*(?P<what>\([^)]*\)|(?:[^\n\\]|\\\r?\n)*)"
    r"|import[ \t]+(?P<mods>(?:[^\n\\]|\\\r?\n)*))", re.M)
_COMMENT = re.compile(r"#[^\n]*")
_NAME = re.compile(r"[^\W\d][\w]*(?:\s*\.\s*[^\W\d][\w]*)*")
_NAME_STRING = re.compile(r"[\"']([\w./:{}-]+)[\"']")
_LISTS_MODULES = re.compile(r"\b(?:iter_modules|walk_packages)\s*\(\s*(?P<arg>[^\n]*)")
LISTS_FILES = re.compile(r"\b(?:r?glob|iglob|iterdir|listdir|scandir|walk)\s*\(|\bls-files\b|\.contents\s*\(")
_OWN_PLACE = re.compile(r"__file__|\bcwd\s*\(|\bgetcwd\b|__path__|importlib[. ]+(?:import\s+)?resources|show-toplevel")
_CLIMBS = re.compile(r"\bparents\s*\[|\.parent\s*\.\s*parent|dirname\(\s*(?:os\.path\.)?dirname|\.\.[/\"']|\bpardir\b"
                     r"|show-toplevel|\bcwd\s*\(|\bgetcwd\b")
CONFIGS = re.compile(r"(^|/)(pyproject\.toml|setup\.cfg|setup\.py|tox\.ini|\.?pytest\.(?:ini|toml)|entry_points\.txt)$")
# a command's entry point loads its module in a process of its own, which a test starting it is credited with
_COMMANDS = re.compile(r"^[ \t]*\[(?:project\.(?:gui-)?scripts|tool\.poetry\.scripts|console_scripts|gui_scripts)\][^\n]*\n"
                       r"(?:(?![ \t]*\[)[^\n]*(?:\n|\Z))*", re.M)


def _dotted(path: str) -> str:
    out = path[:-len(".py")].replace("/", ".")
    return out[:-len(".__init__")] if out.endswith(".__init__") else out


def _imported(path: str, text: str) -> set[str]:
    """Every module the file's imports may load, dotted: `from a.b import c` loads a, a.b, and maybe
    a.b.c; a relative one, by its place in the repository."""
    out: set[str] = set()
    folder = posixpath.dirname(path).split("/") if posixpath.dirname(path) else []
    if "import" not in text:
        return out
    for m in _IMPORT.finditer(text):
        if m["mods"] is not None:
            found = [re.sub(r"\s", "", n[0]) for part in _COMMENT.sub("", m["mods"]).split(",")
                     if (n := _NAME.search(part))]
        else:
            where = re.sub(r"\s", "", m["where"])
            level = len(where) - len(where.lstrip("."))
            base = where[level:]
            if level:
                up = folder[:len(folder) - level + 1]
                base = ".".join([*up, *([base] if base else [])])
            names = [n[0] for part in _COMMENT.sub("", m["what"]).replace("\\", " ").strip("() \t").split(",")
                     if (n := re.search(r"[^\W\d]\w*", part))]
            found = [base, *(f"{base}.{n}" if base else n for n in names)]
        for name in found:
            parts = name.split(".")
            out.update(".".join(parts[:k]) for k in range(1, len(parts) + 1))
    return out - {""}


def _suffixes(path: str, files: Iterable[str]) -> list[str]:
    """The names a file may be imported by, wherever the path to its package starts: `core.mod`,
    `src.pkg.core.mod`. By its bare name only where its folder may be on the path itself: no package."""
    parts = _dotted(path).split(".")
    folder = posixpath.dirname(path)
    inside = f"{folder}/__init__.py" if folder else "__init__.py"
    bare = inside not in files or path == inside
    return [".".join(parts[k:]) for k in range(len(parts) - (0 if bare or len(parts) == 1 else 1))]


def _lists_its_package(text: str, path: str) -> bool:
    """Whether the text lists the modules (pkgutil's, given `pkg.__path__`) of a package `path` is in, or
    of one it doesn't say."""
    above = _dotted(path).split(".")[:-1]
    for m in _LISTS_MODULES.finditer(text):
        arg = re.match(r"(?:path\s*=\s*)?([\w.]+)\.__path__\b", m["arg"])
        if not arg:
            return True
        name = arg[1]
        if alias := (re.search(rf"\bimport\s+([\w.]+)\s+as\s+{re.escape(name)}\b", text) if "." not in name else None):
            name = alias[1]
        last = name.split(".")[-1]
        if last in above or not re.search(rf"\b(?:import|from)\b[^\n]*\b{re.escape(last)}\b", text):
            return True
    return False


class Loaders:
    """`texts`: every Python file of the repository, with the change; `configs`: its CONFIGS files."""

    def __init__(self, texts: Mapping[str, str], configs: Mapping[str, str]) -> None:
        self.texts = texts
        self.configs = "\n".join(_COMMANDS.sub("", re.sub(r"^[ \t]*[#;][^\n]*", "", t, flags=re.M)) for t in configs.values())
        self.by_name: dict[str, set[str]] = defaultdict(set)
        for f, t in texts.items():
            for name in _imported(f, t):
                self.by_name[name].add(f)
        # (kept apart once: a change may add thousands of files)
        self.listers = {f: t for f, t in texts.items() if _LISTS_MODULES.search(t)}
        self.placed = {f: (_CLIMBS.search(t) is not None, LISTS_FILES.search(t) is not None)
                       for f, t in texts.items() if _OWN_PLACE.search(t)}
        # the files with a string that is a dotted name or a path (`"pkg.mod"`, `f"{pkg}.mod"`,
        # `"pkg/mod.py"`, `"mod"`), by each of its parts, and each two in a row
        self.named: dict[tuple[str, ...], set[str]] = defaultdict(set)
        for f, t in texts.items():
            for string in set(_NAME_STRING.findall(t)):
                parts = [x for x in re.split(r"[./:{}]+", string) if x]
                for k, x in enumerate(parts):
                    self.named[(x,)].add(f)
                    self.named[tuple(parts[k:k + 2])].add(f)

    def of(self, path: str) -> set[str] | None:
        """The files loading `path`, directly or through others; None when that can't be told."""
        if not path.endswith(".py") or posixpath.basename(path) in _BY_PLACE or path not in self.texts:
            return None
        if any(f != path and _lists_its_package(t, path) for f, t in self.listers.items()):
            return None
        seen, todo = {path}, [path]
        while todo:
            f = todo.pop()
            parts = _dotted(f).split(".")
            if len(parts) > 1 and re.search(rf"(?<![\w-]){re.escape(parts[-2])}[./]{re.escape(parts[-1])}(?![\w-])", self.configs):
                return None  # loaded as a plugin: by any process
            found = {g for name in _suffixes(f, self.texts) for g in self.by_name.get(name, ())}
            here = posixpath.dirname(f)  # (a script's own folder is on its path)
            found |= {g for g in self.by_name.get(parts[-1], ()) if posixpath.dirname(g) == here}
            found |= self.named.get((parts[-1],) if f == path else tuple(parts[-2:]), set())
            todo += sorted(found - seen)
            seen |= found
        return seen - {path}

    def scanning(self, path: str, is_test) -> set[str]:
        """The files that may read `path` as a file of the tree (where they say LISTS_FILES): those listing files of a folder it is in,
        found from their own place or the repository's top. A test file (`is_test`) reaching out of its
        folder counts though it lists none: it may hand the folder to the code it tests."""
        out = set()
        for f, (climbs, lists) in self.placed.items():
            folder = posixpath.dirname(f)
            if f == path:
                continue
            if lists:
                if climbs or not folder or path.startswith(folder + "/"):
                    out.add(f)
            elif climbs and is_test(f):
                out.add(f)
        return out
