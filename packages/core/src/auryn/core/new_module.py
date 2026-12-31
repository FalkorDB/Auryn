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
from collections.abc import Callable, Iterable, Mapping

# loaded by their place or name, by the interpreter, a runner or a build
_BY_PLACE = {"__init__.py", "__main__.py", "conftest.py", "sitecustomize.py", "usercustomize.py", "setup.py",
             "noxfile.py", "hatch_build.py", "build.py", "fabfile.py", "tasks.py", "dodo.py", "pavement.py", "manage.py"}
_IMPORT = re.compile(
    r"(?:^|[:;])[ \t]*(?:"  # (`try: import x`, `import a; import b`)
    r"from[ \t]+(?P<where>\.*[ \t]*[\w.]*)[ \t]+import[ \t]*(?P<what>\((?:#[^\n]*\n|[^)#])*\)|(?:[^\n\\;]|\\\r?\n)*)"
    r"|import[ \t]+(?P<mods>(?:[^\n\\;]|\\\r?\n)*))", re.M)
_COMMENT = re.compile(r"#[^\n]*")
_NAME = re.compile(r"[^\W\d][\w]*(?:\s*\.\s*[^\W\d][\w]*)*")
_NAME_STRING = re.compile(r"[\"']([\w./:{}-]+)[\"']")
# a module imported by its name in a string: given there (`import_module("x")`, `python -m x`), or not
_BY_STRING = re.compile(r"(?:\b(?:import_module|__import__|run_module|find_spec|importorskip)\s*\(\s*|[\"']-m[\"'],\s*"
                        r"|\bpytest_plugins\s*=\s*)[\"'](\w+)[\"']")
_BY_COMPUTED = re.compile(r"\b(?:import_module|__import__|run_module)\s*\(\s*(?![\"'\s])|\bpytest_plugins\s*=\s*[\[(]")
_LISTS_MODULES = re.compile(r"\b(?:iter_modules|walk_packages)(?:\s*\(\s*(?P<arg>[^\n]*)|\s+(?P<alias>as)\b)|\bpkgutil\s+import\s*(?P<star>\*)")
# a folder named from where the tests run (`Path("src")`, `"src/pkg"`, `Path(".")`, `glob("**/*.py")`)
_FIRST_FOLDER = re.compile(r"[\"'](?:\./)?(\w[\w.-]*|\.|\*\*?)(?:/[^\"'\n]*)?[\"']")
LISTS_FILES = re.compile(r"\b(?:r?glob|iglob|iterdir|listdir|scandir|walk)\s*\(|\bls-files\b|\.contents\s*\(")
_OWN_PLACE = re.compile(r"__file__|\bcwd\s*\(|\bgetcwd\b|__path__|importlib[. ]+(?:import\s+)?resources|show-toplevel")
_CLIMBS = re.compile(r"\bparents\s*\[|\.parent\s*\.\s*parent|dirname\(\s*(?:os\.path\.)?dirname|\.\.[/\"']|\bpardir\b"
                     r"|show-toplevel|\bcwd\s*\(|\bgetcwd\b")
CONFIGS = re.compile(r"(^|/)(pyproject\.toml|setup\.cfg|setup\.py|tox\.ini|\.?pytest\.(?:ini|toml)|entry_points\.txt)$")
DATA = re.compile(r"\.(?:json|toml|ya?ml|ini|cfg|txt|csv)$")
_WORD = re.compile(r"[^\W\d]\w*")
# a command's entry point loads its module in a process of its own, which a test starting it is credited with
_COMMANDS = re.compile(r"^[ \t]*\[(?:project\.(?:gui-)?scripts|tool\.poetry\.scripts|console_scripts|gui_scripts)\][^\n]*\n"
                       r"(?:(?![ \t]*\[)[^\n]*\n)*", re.M)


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
    if posixpath.basename(path) == "__init__.py":
        folder = posixpath.dirname(folder)
    bare = (f"{folder}/__init__.py" if folder else "__init__.py") not in files
    if parts[-1] == "__main__":  # (every script says that word, of itself)
        bare = False
    return [".".join(parts[k:]) for k in range(len(parts) - (0 if bare or len(parts) == 1 else 1))]


def _lists_its_package(text: str, path: str) -> bool:
    """Whether the text lists the modules (pkgutil's, given `pkg.__path__`) of a package `path` is in, or
    of one it doesn't say."""
    above = _dotted(path).split(".")[:-1]
    for m in _LISTS_MODULES.finditer(text):
        if m["arg"] is None:  # (under another name)
            return True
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
    """`texts`: every Python file of the repository, with the change; `configs`: its CONFIGS files; `data`:
    its other files a program may read names from (DATA), asked for when one imports a name it computes."""

    def __init__(self, texts: Mapping[str, str], configs: Mapping[str, str],
                 data: Callable[[], Iterable[str]] = tuple) -> None:
        self.texts = texts
        self.configs = "\n".join(_COMMANDS.sub("", re.sub(r"^[ \t]*[#;][^\n]*", "", t + "\n", flags=re.M)) for t in configs.values())
        self.by_name: dict[str, set[str]] = defaultdict(set)
        for f, t in texts.items():
            for name in _imported(f, t):
                self.by_name[name].add(f)
        # what imports a name it computes may read it from the project's data (a list of plugins in a JSON file)
        self.computed = {f for f, t in texts.items() if _BY_COMPUTED.search(t)}
        self.words: set[str] = set()
        for t in data() if self.computed else ():  # (one at a time, kept as words only)
            self.words.update(m[0] for m in _WORD.finditer(t))
        # (kept apart once: a change may add thousands of files)
        self.listers = {f: t for f, t in texts.items() if _LISTS_MODULES.search(t)}
        self.placed = {f: (_CLIMBS.search(t) is not None, LISTS_FILES.search(t) is not None)
                       for f, t in texts.items() if _OWN_PLACE.search(t)}
        self.from_here = {f: {m[1] for m in _FIRST_FOLDER.finditer(t)} for f, t in texts.items() if LISTS_FILES.search(t)}
        # the files with a string that is a dotted name or a path (`"pkg.mod"`, `f"{pkg}.mod"`,
        # `"pkg/mod.py"`, `"mod"`), by each of its parts, and each two in a row
        self.named: dict[tuple[str, ...], set[str]] = defaultdict(set)
        # (a string that is the name and no more: a dictionary's key as often, so where a string is imported)
        self.alone: dict[str, set[str]] = defaultdict(set)
        for f, t in texts.items():
            for name in _BY_STRING.findall(t):
                self.alone[name].add(f)
            for string in set(_NAME_STRING.findall(t)):
                parts = [x for x in re.split(r"[./:{}]+", string) if x]
                if len(parts) == 1 and f in self.computed:
                    self.alone[parts[0]].add(f)
                for k, x in enumerate(parts):
                    self.named[(x,)].add(f)
                    self.named[tuple(parts[k:k + 2])].add(f)

    def _loading(self, f: str) -> set[str]:
        """The files importing `f`, or naming it in a string, themselves."""
        parts, names = _dotted(f).split("."), _suffixes(f, self.texts)
        found = {g for name in names for g in self.by_name.get(name, ())}
        here = posixpath.dirname(f)  # (a script's own folder is on its path)
        found |= {g for g in self.by_name.get(parts[-1], ()) if posixpath.dirname(g) == here}
        found |= self.named.get(tuple(parts[-2:]), set())
        return found | (self.alone.get(parts[-1], set()) if parts[-1] in names else set())

    def direct(self, path: str) -> set[str]:
        """The files loading the new file `path` themselves (a string may give its name alone: a list
        of modules to import, in a file of data too)."""
        name = _dotted(path).split(".")[-1]
        return (self._loading(path) | self.named.get((name,), set()) | (self.computed if name in self.words else set())) - {path}

    def _loaded_by_place(self, f: str, new: str) -> bool:
        """Whether something no import shows may load `f`, for any test: the interpreter, or the build of
        the folder the `new` file is in, by its name; what lists its package's modules; a config naming
        it as a plugin."""
        parts = _dotted(f).split(".")
        base, folder = posixpath.basename(f), posixpath.dirname(f)
        if base in ("sitecustomize.py", "usercustomize.py") or (
                base in _BY_PLACE - {"__init__.py", "__main__.py", "conftest.py"}
                and (not folder or new.startswith(folder + "/"))):
            return True
        if any(g != f and _lists_its_package(t, f) for g, t in self.listers.items()):
            return True
        name = rf"(?<![\w-]){re.escape(parts[-2])}[./]{re.escape(parts[-1])}(?![\w-])" if len(parts) > 1 else None
        # (`-p plugin`, `x = plugin:main`, `"plugin"`: the bare word may be anything)
        alone = rf"(?:-p[ \t]*|=[ \t]*|[\"']){re.escape(parts[-1])}(?::[\w.]+)?(?=[\"'\s]|$)" if parts[-1] in _suffixes(f, self.texts) else None
        return any(p and re.search(p, self.configs) for p in (name, alone))

    def of(self, path: str) -> set[str] | None:
        """The files loading `path`, directly or through others; None when that can't be told."""
        if not path.endswith(".py") or posixpath.basename(path) in _BY_PLACE or path not in self.texts:
            return None
        seen, todo = {path}, [path]
        while todo:
            f = todo.pop()
            if self._loaded_by_place(f, path):
                return None
            found = self.direct(path) if f == path else self._loading(f)
            todo += sorted(found - seen)
            seen |= found
        return seen - {path}

    def scanning(self, path: str, is_test) -> set[str]:
        """The files that may read `path` as a file of the tree (where they say LISTS_FILES): those listing
        files of a folder it is in, found from their own place or the repository's top. A test file (`is_test`) reaching out of its
        folder counts though it lists none: it may hand the folder to the code it tests."""
        top = {path.split("/")[0], ".", "*", "**"}
        out = {f for f, first in self.from_here.items() if first & top}
        for f, (climbs, lists) in self.placed.items():
            folder = posixpath.dirname(f)
            if lists and (climbs or not folder or path.startswith(folder + "/")) or not lists and climbs and is_test(f):
                out.add(f)
        return out - {path}
