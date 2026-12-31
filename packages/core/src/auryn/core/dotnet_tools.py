"""The .NET side of the `dotnet` runner (test_collect). Coverage comes from Microsoft's own
`dotnet-coverage` tool: the assemblies are instrumented beforehand (`dotnet-coverage instrument`,
which needs no profiler, so it works on every platform the SDK runs on), each test class runs under
`dotnet-coverage collect`, and each class's report is
converted to Microsoft's XML coverage format (`dotnet-coverage merge -f xml`, which Visual Studio
exports too), read by test_impact like any other runner's report. The tool is the one on PATH, else a pinned
version installed once with `dotnet tool install` into `~/.auryn/cache/dotnet-coverage`.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from collections import defaultdict
from dataclasses import dataclass, field

from auryn.core.home import home_dir

COVERAGE_VERSION = "18.12.0"  # dotnet-coverage, when none is on PATH
COVERAGE_ENV = {"DOTNET_COVERAGE_NOLOGO": "1", "DOTNET_COVERAGE_TELEMETRY_OPTOUT": "1"}
# Settings for `instrument` and `collect`: no attribute is excluded. The tool's defaults leave out
# methods marked [ExcludeFromCodeCoverage], [DebuggerNonUserCode], [GeneratedCode] and the like, and
# a change to one would then select none of the tests that run it.
COVERAGE_SETTINGS = """<?xml version="1.0" encoding="utf-8"?>
<Configuration>
  <CodeCoverage>
    <Attributes mergeDefaults="False">
      <Exclude />
    </Attributes>
  </CodeCoverage>
</Configuration>
"""


def find_dotnet(env: dict[str, str]) -> str:
    """The `dotnet` the tests build with: on the runner's PATH, else in $DOTNET_ROOT."""
    found = shutil.which("dotnet", path=env.get("PATH"))
    if not found and env.get("DOTNET_ROOT"):
        exe = os.path.join(env["DOTNET_ROOT"], "dotnet" + (".exe" if os.name == "nt" else ""))
        found = exe if os.path.exists(exe) else None
    if not found:
        raise ValueError("no `dotnet` on PATH or in $DOTNET_ROOT: the dotnet runner needs the SDK the tests build with")
    return found


def coverage_tool(dotnet: str, env: dict[str, str], log=lambda msg: None) -> str:
    """`dotnet-coverage`: the one on PATH, else version COVERAGE_VERSION, installed once."""
    found = shutil.which("dotnet-coverage", path=env.get("PATH"))
    if found:  # absolute: it runs from each test application's folder
        return os.path.abspath(found)
    where = home_dir() / "cache" / "dotnet-coverage" / COVERAGE_VERSION
    exe = where / ("dotnet-coverage" + (".exe" if os.name == "nt" else ""))
    if not exe.exists():
        log(f"  installing dotnet-coverage {COVERAGE_VERSION} (dotnet tool install)")
        res = subprocess.run([dotnet, "tool", "install", "dotnet-coverage", "--version", COVERAGE_VERSION,
                              "--tool-path", str(where)], capture_output=True, text=True, env=env, timeout=900)
        if res.returncode != 0 and not exe.exists():  # another run may have installed it first
            raise ValueError(f"couldn't install dotnet-coverage {COVERAGE_VERSION}: "
                             f"{(res.stdout + res.stderr).strip()[-1500:]}")
    return str(exe)


def _digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_settings(folder: str) -> str:
    path = os.path.join(folder, "auryn.coverage.config")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(COVERAGE_SETTINGS)
    return path


def instrument(tool: str, files: list[str], backups: str, env: dict[str, str], settings: str | None = None) -> None:
    """Instruments each assembly in place with `dotnet-coverage instrument`, which rewrites its .pdb
    too; copies of the originals of both are kept in `backups` (listed in its backups.txt for
    `restore`). Identical copies (one library in several test applications' folders) are
    instrumented once, and the result copied."""
    left = [f + ".orig" for f in files if os.path.exists(f + ".orig")]
    if left:  # an earlier recording was stopped before it put them back: these may be instrumented
        raise ValueError(f"{left[0]} is left from an interrupted recording: rebuild the test projects "
                         "(or put the .orig files back) first")
    done: dict[str, str] = {}  # the original assembly's digest -> an instrumented copy of it
    with open(os.path.join(backups, "backups.txt"), "a", encoding="utf-8") as index:
        for n, f in enumerate(files):
            pair = [f] + [p for p in [os.path.splitext(f)[0] + ".pdb"] if os.path.exists(p)]
            for g in pair:
                keep = os.path.join(backups, f"{n}-{os.path.basename(g)}")
                shutil.copyfile(g, keep)
                index.write(f"{keep}\t{g}\n")
            index.flush()
            key = _digest(f) + "".join(_digest(g) for g in pair[1:])
            if key in done:
                for src, dst in zip([done[key], os.path.splitext(done[key])[0] + ".pdb"], pair):
                    shutil.copyfile(src, dst)
                continue
            res = subprocess.run([tool, "instrument", "--nologo", *(["-s", settings] if settings else []), f],
                                 capture_output=True, text=True,
                                 env={**env, **COVERAGE_ENV}, timeout=900)
            if res.returncode != 0:
                raise ValueError(f"dotnet-coverage instrument {os.path.basename(f)} exited with code "
                                 f"{res.returncode}: {(res.stdout + res.stderr).strip()[-1500:]}")
            done[key] = f


def restore(backups: str) -> None:
    """Puts back every assembly `instrument` replaced (its backups.txt), last first, and removes the
    `.orig` copies `dotnet-coverage instrument` leaves beside them."""
    index = os.path.join(backups, "backups.txt")
    if not os.path.exists(index):
        return
    with open(index, encoding="utf-8") as fh:
        pairs = [ln.rstrip("\n").split("\t") for ln in fh if "\t" in ln]
    for backup, original in reversed(pairs):
        shutil.copyfile(backup, original)
    for _, original in pairs:  # once every original is back
        if os.path.exists(original + ".orig"):
            os.remove(original + ".orig")


# -- the test applications ------------------------------------------------------------------------

@dataclass
class App:
    project: str          # the project file, relative to the runner's root
    path: str             # the built test application (.dll), run with `dotnet exec`
    args: list[str]       # the project's own Microsoft.Testing.Platform arguments


def evaluate(dotnet: str, project: str, cwd: str, env: dict[str, str], framework: str | None = None) -> App:
    """The test application a project builds (for `framework`, of a project that builds for several)
    and the arguments `dotnet test` gives it (`TestingPlatformCommandLineArguments`: a filter of the
    project's, an exit code it ignores)."""
    res = subprocess.run([dotnet, "msbuild", project, "-nologo", *([f"-property:TargetFramework={framework}"] if framework else []),
                          "-getProperty:TargetPath",
                          "-getProperty:TestingPlatformCommandLineArguments", "-getProperty:IsTestingPlatformApplication",
                          "-getProperty:TargetFrameworks", "-getProperty:TargetFramework"],
                         capture_output=True, text=True, env=env, cwd=cwd, timeout=600)
    if res.returncode != 0:
        raise ValueError(f"couldn't evaluate {project}: {(res.stdout + res.stderr).strip()[-1500:]}")
    try:
        props = json.loads(res.stdout[res.stdout.index("{"):])["Properties"]
    except (ValueError, KeyError) as e:
        raise ValueError(f"couldn't read {project}'s properties from msbuild: {res.stdout.strip()[-500:]}") from e
    if not props.get("TargetPath"):
        several = props.get("TargetFrameworks") or "several target frameworks"
        raise ValueError(f"{project} builds for {several}: name the one to run with the runner's `framework`")
    if (props.get("IsTestingPlatformApplication") or "").lower() != "true":
        raise ValueError(f"{project} is not a Microsoft.Testing.Platform test application (VSTest projects "
                         "aren't supported yet)")
    path = props["TargetPath"]
    if not os.path.exists(path):
        raise ValueError(f"{project} isn't built: {path} is missing")
    if not os.path.exists(os.path.join(os.path.dirname(path), "xunit.v3.core.dll")):
        raise ValueError(f"{project}: only xUnit v3 test projects are supported yet")
    return App(project=project, path=path, args=shlex.split(props.get("TestingPlatformCommandLineArguments") or ""))


def test_name(display: str, cls: str | None = None) -> tuple[str, str] | None:
    """(class, method) of an xUnit display name with its class (`Ns.Outer+Inner.Method(x: 1)`)."""
    name = display.strip().split("(", 1)[0].strip()
    if cls and name.startswith(cls + "."):
        return cls, name[len(cls) + 1:]
    if "." not in name:
        return None
    c, m = name.rsplit(".", 1)
    return (c, m) if c and m else None


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SUMMARY_LINE = re.compile(r"^  [a-z][a-z ]*: \S")  # the summary's `  duration: 373ms`, `  total: 5`


def parse_listing(text: str, unnamed: list[str] | None = None) -> dict[str, set[str]]:
    """{class: methods} from `--list-tests`: one display name with its class per indented line,
    up to the discovery summary. A test named otherwise (a `DisplayName`, a theory row's
    `TestDisplayName`) has no class: it goes to `unnamed`. Its class still runs whole when another of
    its tests is listed, and one listed by none is a class no runner lists, selected on every change."""
    out: dict[str, set[str]] = {}
    for line in text.splitlines():
        line = _ANSI.sub("", line).rstrip("\r")
        if line.lstrip().startswith(("Test discovery summary", "Test run summary")):
            break
        if not line.startswith("  ") or line.startswith("   ") or not line.strip() or _SUMMARY_LINE.match(line):
            continue
        got = test_name(line)
        if not got:
            if unnamed is not None:
                unnamed.append(line.strip())
            continue
        out.setdefault(got[0], set()).add(got[1])
    return out


def listing_rows(text: str) -> Counter:
    """How many tests (a theory's data rows each) `--list-tests` lists per class."""
    out: Counter = Counter()
    for line in text.splitlines():
        line = _ANSI.sub("", line).rstrip("\r")
        if line.lstrip().startswith(("Test discovery summary", "Test run summary")):
            break
        if line.startswith("  ") and not line.startswith("   ") and line.strip() and not _SUMMARY_LINE.match(line):
            if got := test_name(line):
                out[got[0]] += 1
    return out


@dataclass
class Outcomes:
    ran: set[str]         # methods that ran (passed or failed)
    failed: set[str]
    skipped: set[str]
    secs: float
    reasons: dict[str, dict[str, int]] = field(default_factory=dict)  # skipped method -> reason -> cases


# A test attribute that skips its method wherever it runs: xUnit's `Skip = "..."` on [Fact] / [Theory]
# (and their subclasses, such as [ConditionalFact]) or on one [InlineData] case, NUnit's and MSTest's
# [Ignore("...")]. Such a test never runs anywhere, so it leaves its class's coverage whole. A skip
# decided at run time is not one: elsewhere the test may run (`Assert.Skip`, `Skip.If`, a condition
# attribute, a platform filter, xUnit v3's `SkipWhen` / `SkipUnless`).
_TEST_ATTR = re.compile(r"(?:Fact|Theory|Test|TestMethod|DataTestMethod|TestCase)(?:Attribute)?$")
_CASE_ATTR = re.compile(r"(?:InlineData|TestCase|DataRow)(?:Attribute)?$")  # one case of a theory
_CONDITIONAL = re.compile(r"\b(?:SkipWhen|SkipUnless|SkipType|SkipExceptions|Until)\s*=")  # NUnit: Ignore(Until = date)
_SKIP_ARG = re.compile(r'\bSkip\s*=\s*\x00(\d+)\x00')
_IGNORE_ARG = re.compile(r'^\s*\(\s*(?:\x00(\d+)\x00)?')
_TYPE_DECL = re.compile(
    r"((?:\[[^\[\]]*\]\s*)*)"
    r"(?:(?:public|protected|internal|private|static|abstract|sealed|partial|readonly|ref|unsafe|new|file)\s+)*"
    r"\b(?:class|struct|record(?:\s+(?:class|struct))?)\s+(\w+)\s*(?:<[^{;()]*?>)?\s*(?:\([^)]*\))?\s*"
    r"(?::\s*([^{;]+?))?\s*(?:where\b[^{;]*)?\{")
_METHOD_DECL = re.compile(
    r"((?:\[[^\[\]]*\]\s*)*)"  # the attribute lists
    r"((?:(?:public|protected|internal|private|static|virtual|override|abstract|async|sealed|new|unsafe|extern)\s+)+)"
    r"[\w<>\[\],.?() ]*?\b(\w+)\s*(?:<[^>()]*>)?\s*\(")


def _decode(raw: str) -> str:
    """A regular C# string literal's text: its escapes decoded (`\"`, `\\`, `\n`, `#`, ...)."""
    simple = {"'": "'", '"': '"', "\\": "\\", "0": "\0", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f",
              "n": "\n", "r": "\r", "t": "\t", "v": "\v"}

    def one(m: re.Match) -> str:
        e = m.group(1)
        if e[0] in "uUx":
            try:
                return chr(int(e[1:], 16))
            except (ValueError, OverflowError):
                return m.group(0)
        return simple.get(e, m.group(0))
    return re.sub(r"\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{1,4}|.)", one, raw)


_INTERESTING = re.compile(r"//|/\*|[@$]+\"|\"|'|[@$]")


def _scan(text: str) -> tuple[str, list[str]]:
    """The source with its comments blanked and each string or char literal replaced by a same-length
    `\0<n>\0...` token (the literal's text in the list at n), so that braces, brackets and names are
    read outside them. Interpolated strings keep their text as written."""
    out: list[str] = []
    strings: list[str] = []
    i, n = 0, len(text)
    while i < n:
        nxt = _INTERESTING.search(text, i)
        if nxt is None:
            out.append(text[i:])
            break
        out.append(text[i:nxt.start()])
        i = nxt.start()
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", text[i:j]))
            i = j
        elif c == '"' or (c in "@$" and text[i:i + 3].lstrip("@$").startswith('"')):
            k = i
            while text[k] in "@$":
                k += 1
            verbatim = "@" in text[i:k]
            if text.startswith('"""', k):  # a raw string literal
                q = len(re.match(r'"+', text[k:]).group(0))
                j = text.find('"' * q, k + q)
                j = n if j < 0 else j + q
                body = text[k + q:j - q]
            else:
                j = k + 1
                while j < n:
                    if verbatim and text.startswith('""', j):
                        j += 2
                    elif not verbatim and text[j] == "\\":
                        j += 2
                    elif text[j] == '"' or (not verbatim and text[j] == "\n"):
                        break
                    else:
                        j += 1
                raw = text[k + 1:j]
                j = min(j + 1, n)
                body = raw.replace('""', '"') if verbatim else _decode(raw)
            token = f"\x00{len(strings)}\x00"
            strings.append(body)
            out.append(token + re.sub(r"[^\n]", " ", text[i:j])[len(token):] if len(token) <= j - i else token)
            i = j
        elif c == "'":
            m = re.match(r"'(?:\\.[^']*|[^'\\])'", text[i:])
            j = i + (len(m.group(0)) if m else 1)
            out.append(" " * (j - i))
            i = j
        else:  # a lone `@` or `$`
            out.append(c)
            i += 1
    return "".join(out), strings


def _attributes(lists: str) -> list[tuple[str, str]]:
    """(name, arguments) of each attribute in `[A, B(x)] [C]` (comments and strings already tokens)."""
    out = []
    for body in re.findall(r"\[([^\[\]]*)\]", lists):
        depth, start = 0, 0
        for k, ch in enumerate(body + ","):
            if ch in "(<":
                depth += 1
            elif ch in ")>":
                depth -= 1
            elif ch == "," and depth == 0:
                part = body[start:k].strip()
                start = k + 1
                m = re.match(r"(?:\w+\s*:\s*)?([\w.]+)\s*(.*)$", part, re.S)
                if m:
                    out.append((m.group(1).rsplit(".", 1)[-1], m.group(2)))
    return out


@dataclass
class _Decl:
    test: bool = False                                  # carries a test attribute
    whole: set[str] = field(default_factory=set)        # reasons that skip every case of it
    cases: dict[str, int] = field(default_factory=dict)  # reason -> how many of its cases it skips
    conditional: bool = False                           # a skip decided at run time
    attributed: bool = False                            # carries attributes (else it inherits its base's)


def _method_decl(attrs: list[tuple[str, str]], strings: list[str]) -> _Decl:
    d = _Decl(attributed=bool(attrs))
    sources = False
    for name, args in attrs:
        if _CONDITIONAL.search(args):
            d.conditional = True
        reasons = [strings[int(i)].strip() for i in _SKIP_ARG.findall(args)]
        if re.match(r"Ignore(?:Attribute)?$", name):
            m = _IGNORE_ARG.match(args)
            reasons.append(strings[int(m.group(1))].strip() if m and m.group(1) else "")
        if _TEST_ATTR.search(name) and not _CASE_ATTR.match(name):
            d.test = True
        if _CASE_ATTR.match(name):
            for r in reasons:
                d.cases[r] = d.cases.get(r, 0) + 1
        elif _TEST_ATTR.search(name) or re.match(r"Ignore(?:Attribute)?$", name):  # every case of it
            d.whole.update(reasons)
        elif reasons:  # a data source's (`MemberData(..., Skip = "...")`): its rows, how many unknown
            sources = True
    if sources and not d.whole:  # (a test attribute's Skip skips the theory before any row is read)
        d.conditional = True
    return d


_NAMESPACE = re.compile(r"\bnamespace\s+([\w.]+)\s*([;{])")
_USING = re.compile(r"(?:^|(?<=[;{}]))\s*(global\s+)?using\s+(?!static\b)([\w.]+)\s*;", re.M)
_ALIAS = re.compile(r"(?:^|(?<=[;{}]))\s*(global\s+)?using\s+(\w+)\s*=", re.M)


def _parents(ns: str) -> list[str]:
    """`A.B.C` -> [`A.B.C`, `A.B`, `A`, ``]: where a name used in namespace A.B.C is looked up."""
    parts = ns.split(".") if ns else []
    return [".".join(parts[:k]) for k in range(len(parts), -1, -1)]


def _type_skip_reasons(attrs: list[tuple[str, str]], strings: list[str]) -> set[str]:
    """Static skip reasons declared on a class: NUnit's and MSTest's `[Ignore("...")]`. No framework
    skips a class through another attribute's `Skip = "..."` (xUnit has no class-level skip), so a
    `Skip` on any other class attribute is metadata, not a skip."""
    reasons: set[str] = set()
    for name, args in attrs:
        if re.match(r"Ignore(?:Attribute)?$", name) and not _CONDITIONAL.search(args):
            m = _IGNORE_ARG.match(args)
            reasons.add(strings[int(m.group(1))].strip() if m and m.group(1) else "")
    return reasons


class StaticSkips:
    """The C# test methods of a repository whose skips are static, by class: what they declare and
    what each class extends, read from the sources (comments and string contents ignored). A type is
    known by its project (the folder of the nearest `.csproj`), namespace and nesting, so a partial
    class's files add up and another project's type of the same name stays apart. A base is resolved
    the way the compiler looks it up: the enclosing types, then each enclosing namespace and the
    `using`s declared in it, innermost first, then the global namespace with the file's top-level
    `using`s and its project's global ones. A base found nowhere (another assembly's) adds nothing;
    one that two other projects declare differently is not known."""

    def __init__(self, root: str):
        # (project, container, name) -> bases [(name, scopes)], {method: declaration}
        self.types: dict[tuple[str, str, str], tuple[list[tuple[str, list[list[str]] | None]], dict[str, _Decl]]] = {}
        self.type_skips: dict[tuple[str, str, str], set[str]] = {}
        # (type, base name): bases written only on a part inside `#if` (compiled or not): no class skip
        self.region_bases: set[tuple[tuple[str, str, str], str]] = set()
        self.sure_bases: set[tuple[tuple[str, str, str], str]] = set()
        self.by_name: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        self.by_file: dict[tuple[str, tuple[str, ...]], tuple[str, str, str]] = {}  # (path, nesting) -> type
        files = []
        projects: dict[str, str] = {}  # folder -> its project's folder
        for folder, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d not in ("bin", "obj", "node_modules") and not d.startswith(".")]
            rel = os.path.relpath(folder, root).replace(os.sep, "/")
            rel = "" if rel == "." else rel
            parent = rel.rpartition("/")[0] if "/" in rel else ""
            projects[rel] = rel if any(n.endswith(".csproj") for n in names) else projects.get(parent, "")
            for name in names:
                if name.endswith(".cs"):
                    path = os.path.join(folder, name)
                    try:
                        with open(path, encoding="utf-8-sig", errors="replace") as fh:
                            text = fh.read()
                    except OSError:
                        continue
                    files.append((f"{rel}/{name}" if rel else name, projects[rel], *_scan(text)))
        global_usings: dict[str, set[str]] = defaultdict(set)
        global_aliases: dict[str, set[str]] = defaultdict(set)
        for _, project, code, _ in files:
            global_usings[project].update(m.group(2) for m in _USING.finditer(code) if m.group(1))
            global_aliases[project].update(m.group(2) for m in _ALIAS.finditer(code) if m.group(1))
        for path, project, code, strings in files:
            aliases = global_aliases[project] | {m.group(2) for m in _ALIAS.finditer(code)}
            self._read(path, project, code, strings, sorted(global_usings[project]), aliases)

    def _read(self, path: str, project: str, code: str, strings: list[str], global_usings: list[str],
              aliases: set[str] = frozenset()) -> None:
        close: dict[int, int] = {}  # each `{`'s matching `}`
        stack: list[int] = []
        for k, ch in enumerate(code):
            if ch == "{":
                stack.append(k)
            elif ch == "}" and stack:
                close[stack.pop()] = k
        # namespace declarations: (open, close, name); a file-scoped one spans the rest of the file
        decls = []
        for m in _NAMESPACE.finditer(code):
            o = m.end() - 1
            decls.append((o, close.get(o, len(code)) if m.group(2) == "{" else len(code), m.group(1)))
        usings = [(m.start(), m.group(2)) for m in _USING.finditer(code) if not m.group(1)]

        def lookup(at: int, nesting: tuple[str, ...]) -> tuple[str, list[list[str]]]:
            """The namespace at `at`, and the scopes a name used there is looked up in, in order (one
            list per step: the types of the namespaces in a step are searched together)."""
            enclosing = sorted((d for d in decls if d[0] < at < d[1]), key=lambda d: d[0])
            names = []
            for _, _, n in enclosing:
                names.append(f"{names[-1]}.{n}" if names else n)
            ns = names[-1] if names else ""
            steps: list[list[str]] = [[".".join(filter(None, [ns, *nesting[:k]]))] for k in range(len(nesting), 0, -1)]
            for i in range(len(enclosing) - 1, -1, -1):
                o, c, _ = enclosing[i]
                parts = names[i].split(".")
                outer = names[i - 1] if i else ""
                # `namespace A.B` is A.B, then A, each before what encloses the declaration
                for k in range(len(parts), len(outer.split(".")) if outer else 0, -1):
                    steps.append([".".join(parts[:k])])
                # the `using`s declared in this declaration itself, not in one nested in it
                # (a name a `using` in `namespace N` imports may be N's own: `N.Support` before `Support`)
                steps.append([f"{q}.{u}" if q else u for p, u in usings
                              if o < p < c and not any(o < d[0] < p < d[1] for d in decls)
                              for q in _parents(names[i])])
            steps.append([""])
            steps.append([u for p, u in usings if not any(d[0] < p < d[1] for d in decls)] + global_usings)
            return ns, [s for s in steps if s]

        spans = []  # (open, close, name, bases as written, skip reasons)
        # `#if` ... `#endif` regions: a type declared in one may not be compiled (its skips are unknown)
        regions, depth_at = [], []
        for m in re.finditer(r"^[ \t]*#[ \t]*(if|endif)\b", code, re.M):
            if m.group(1) == "if":
                depth_at.append(m.start())
            elif depth_at:
                regions.append((depth_at.pop(), m.start()))
        regions += [(a, len(code)) for a in depth_at]
        for m in _TYPE_DECL.finditer(code):
            o = m.end() - 1
            bases = [re.sub(r"[<(].*", "", b, flags=re.S).strip() for b in _split_top(m.group(3) or "")]
            start = max(code.rfind(ch, 0, m.start(1)) for ch in ";{}")
            in_region = any(a < m.start(2) < b for a, b in regions)
            has_directive = "#" in code[start + 1:m.start(2)]
            skips = set() if (in_region or has_directive) else _type_skip_reasons(_attributes(m.group(1)), strings)
            spans.append((o, close.get(o, len(code)), m.group(2), [b for b in bases if b], skips, in_region))
        owners = []
        for o, c, name, bases, skips, in_region in spans:
            nesting = tuple(x[2] for x in spans if x[0] < o < x[1])
            ns, steps = lookup(o, nesting)
            key = (project, ".".join(filter(None, [ns, *nesting])), name)
            self.by_file[(path, (*nesting, name))] = key
            self.by_name[name].add(key)
            if skips:
                self.type_skips.setdefault(key, set()).update(skips)
            got = self.types.setdefault(key, ([], {}))
            for written in bases:
                qualifier, _, simple = written.rpartition(".")
                if in_region:
                    self.region_bases.add((key, simple))
                else:
                    self.sure_bases.add((key, simple))
                if (qualifier.split(".")[0] if qualifier else simple) in aliases:  # `using Base = X.Base;`
                    got[0].append((simple, None))  # not resolved: unknown
                    continue
                where = [[f"{s}.{qualifier}" if s else qualifier for s in step] for step in steps] if qualifier else steps
                if (simple, where) not in got[0]:
                    got[0].append((simple, where))
            owners.append((o, c, key))
        for m in _METHOD_DECL.finditer(code):
            at = m.start(3)
            owner = min(((c - o, key) for o, c, key in owners if o < at < c), default=None)
            if owner is None:
                continue
            decl = _method_decl(_attributes(m.group(1)), strings)
            start = max(code.rfind(ch, 0, m.start(1)) for ch in ";{}")
            if "#" in code[start + 1:m.start(3)]:  # a preprocessor directive among its attributes: unknown
                decl = _Decl(attributed=True, conditional=True)
            if not m.group(1) and code[:m.start(2)].rstrip().endswith("]"):
                decl = _Decl(attributed=True, conditional=True)  # attributes it couldn't read: unknown
            if not decl.test and not decl.attributed and "override" not in m.group(2):
                continue
            methods = self.types[owner[1]][1]
            if any(a < owner_at < b for a, b in regions for owner_at in [m.start(3)]):
                decl = _Decl(attributed=True, conditional=True)  # compiled or not by the build's symbols
            methods[m.group(3)] = _merge(methods.get(m.group(3)), decl)

    def _bind(self, project: str, simple: str, where: list[list[str]]) -> list[tuple[str, str, str]]:
        """The types a base named `simple` binds to: in the first step that has one, its own
        project's if it has one there, else every other project's (they must agree)."""
        candidates = self.by_name.get(simple, set())
        for step in where:
            found = [k for k in candidates if k[1] in step]
            if found:
                own = [k for k in found if k[0] == project]
                return own or found
        return []

    def _declarations(self, key, method: str, seen: set) -> list[_Decl] | None:
        """The declarations of `method` that a class runs: its own if it has a test attribute there,
        else what it inherits, nearest first; None when that can't be told for sure."""
        if key in seen:
            return []
        seen.add(key)
        bases, methods = self.types[key]
        decl = methods.get(method)
        if decl is not None and (decl.test or decl.attributed):
            return [decl] if decl.test else None  # attributes, none of them a test's: can't tell
        found: list[_Decl] = []
        for simple, where in bases:
            if where is None:
                return None
            got = [self._declarations(k, method, seen) for k in self._bind(key[0], simple, where)]
            if any(g is None for g in got):
                return None
            got = [g for g in got if g]
            if len(got) > 1 and any(g != got[0] for g in got[1:]):
                return None  # two types it may bind to answer differently
            if got:
                found += got[0]
        return found

    def _class_skips(self, key: tuple[str, str, str], seen: set[tuple[str, str, str]]) -> set[str]:
        """Static skip reasons declared on `key` or a base it surely extends: a base written only
        inside `#if` adds none, and one bound to several types adds only the reasons all declare."""
        if key in seen:
            return set()
        seen.add(key)
        reasons = set(self.type_skips.get(key, ()))
        for simple, where in self.types[key][0]:
            if where is None or ((key, simple) in self.region_bases and (key, simple) not in self.sure_bases):
                continue
            alternatives = [self._class_skips(base, set(seen)) for base in self._bind(key[0], simple, where)]
            if alternatives:
                reasons.update(set.intersection(*alternatives))
        return reasons

    def excused(self, runner_id: str, outcomes: "Outcomes") -> set[str]:
        """The methods of the class `runner_id` names (`path/File.cs::Outer::Inner`) whose every case
        `outcomes` skipped is a static skip of that method, with the reason it reported."""
        path, _, rest = runner_id.partition("::")
        key = self.by_file.get((path, tuple(rest.split("::"))))
        if key is None:
            return set()
        class_skips = self._class_skips(key, set())
        out = set()
        for method, reasons in outcomes.reasons.items():
            decls = self._declarations(key, method, set())
            if not decls:
                continue
            d = decls[0]
            if d.conditional:
                continue
            whole = d.whole | class_skips
            if all(r in whole or d.cases.get(r, 0) >= count for r, count in reasons.items()):
                out.add(method)
        return out


def _split_top(text: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for k, ch in enumerate(text + ","):
        if ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:k])
            start = k + 1
    return parts


def _merge(a: _Decl | None, b: _Decl) -> _Decl:
    """Two declarations of one name in one class (overloads): a skip counts only if both agree."""
    if a is None:
        return b
    if a == b:
        return a
    return _Decl(test=a.test or b.test, conditional=True, attributed=True)


UNNAMED = "display name: "  # the key of a test reported by a display name without its class


def read_junit(path: str) -> Outcomes | None:
    """A JUnit XML report's methods by outcome (xUnit's --report-xunit-junit)."""
    out = Outcomes(set(), set(), set(), 0.0)
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:  # cut short (a timeout, a crash): no report
        return None
    for case in root.iter("testcase"):
        name = case.get("name") or ""
        got = test_name(name, case.get("classname"))
        # a test named by a display name without its class (only this class runs): by that name, so
        # that its skip or failure counts; marked, so that no method's static skip excuses it
        method = got[1] if got else f"{UNNAMED}{name.split('(', 1)[0].strip() or name}"
        try:
            out.secs += float(case.get("time") or 0)
        except ValueError:
            pass
        skipped = case.find("skipped")
        if skipped is not None:
            out.skipped.add(method)
            reason = (skipped.get("message") or skipped.text or "").strip()
            got = out.reasons.setdefault(method, {})
            got[reason] = got.get(reason, 0) + 1
            continue
        out.ran.add(method)
        if case.find("failure") is not None or case.find("error") is not None:
            out.failed.add(method)
    return out  # (a theory with a case skipped and one run is in both)


_SKIP_DIRS = {"node_modules", "obj"}  # (and hidden folders: .git, .vs)


def _app_framework(path: str) -> str | None:
    """The target framework an application's `*.runtimeconfig.json` names (`runtimeOptions.tfm`)."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            tfm = json.load(f).get("runtimeOptions", {}).get("tfm")
    except (OSError, ValueError, AttributeError):
        return None
    return tfm if isinstance(tfm, str) else None


def app_folders(root: str, framework: str | None = None) -> list[str]:
    """The output folders of every application the repository builds, a test project's or not: those
    under a project's `bin/` holding a `*.runtimeconfig.json` (`bin/Debug/net8.0/`), of `framework`
    when it is named (the file's own `tfm`; one that names none is kept). A test may start one as a
    process of its own (a server, a second version of a service), which then runs the repository's
    code from that folder's copies of its assemblies."""
    out: set[str] = set()
    for here, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        if "bin" in dirs and any(f.endswith((".csproj", ".vbproj", ".fsproj")) for f in files):
            for sub, _, names in os.walk(os.path.join(here, "bin")):
                configs = [os.path.join(sub, n) for n in names if n.endswith(".runtimeconfig.json")]
                # (a runtimeconfig names the base framework: net8.0 for net8.0-windows)
                if configs and (framework is None or any(_app_framework(c) in (framework.split("-")[0], None)
                                                         for c in configs)):
                    out.add(sub)
            dirs.remove("bin")
    return sorted(out)


def project_assemblies(app_path: str) -> set[str]:
    """The assemblies (file names) a test application's projects build: the application's and those
    of its project references, by its `.deps.json` (libraries of type `project`)."""
    try:
        with open(os.path.splitext(app_path)[0] + ".deps.json", encoding="utf-8-sig") as fh:
            deps = json.load(fh)
    except (OSError, ValueError):
        return set()
    projects = {k for k, v in (deps.get("libraries") or {}).items() if (v or {}).get("type") == "project"}
    out: set[str] = set()
    for libs in (deps.get("targets") or {}).values():
        for key, lib in (libs or {}).items():
            if key in projects:
                out |= {posixpath.basename(f) for f in ((lib or {}).get("runtime") or {})}
    return out


# -- test classes in the sources ------------------------------------------------------------------

_CS_SKIP = {"bin", "obj", "artifacts", "node_modules", ".git", ".vs"}
_KEYWORD_TYPE = {"class", "struct", "interface", "record"}
_IDENT = re.compile(r"@?(?:[^\W\d]|_)\w*")  # C# identifiers are Unicode letters, digits and _


def _cs_code(text: str) -> str:
    """C# with comments, strings, characters and preprocessor lines blanked (lengths kept), so that
    its braces and names can be read."""
    out = list(text)
    n, i = len(text), 0

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    def string_end(i: int) -> int:
        """Past the end of the string literal starting at i (its prefix $ @ included)."""
        j = i
        interp = verbatim = False
        while j < n and text[j] in "$@":
            interp |= text[j] == "$"
            verbatim |= text[j] == "@"
            j += 1
        if text.startswith('"""', j):  # a raw string: as many quotes close it as opened it
            q = j
            while q < n and text[q] == '"':
                q += 1
            quotes = q - j
            end = text.find('"' * quotes, q)
            return n if end < 0 else end + quotes
        j += 1  # the opening quote
        depth = 0
        while j < n:
            c = text[j]
            if depth:
                if c in "\"'" or (c in "$@" and j + 1 < n and text[j + 1] in '"$@'):
                    j = string_end(j) if c != "'" else char_end(j)
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
                continue
            if c == "\\" and not verbatim:
                j += 2
                continue
            if c == '"':
                if verbatim and text.startswith('""', j):
                    j += 2
                    continue
                return j + 1
            if c == "\n" and not verbatim:
                return j
            if interp and c == "{":
                if text.startswith("{{", j):
                    j += 2
                    continue
                depth = 1
            j += 1
        return n

    def char_end(i: int) -> int:
        j = i + 1
        while j < n and text[j] not in "'\n":
            j += 2 if text[j] == "\\" else 1
        return j + 1

    line_start = True
    while i < n:
        c = text[i]
        if line_start and c == "#":
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
            continue
        if c not in " \t\r":
            line_start = c == "\n"
        if c == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif c == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end)
            i = end
        elif c == '"' or (c in "$@" and i + 1 < n and text[i + 1] in '"$@'):
            end = string_end(i)
            blank(i, end)
            i = end
        elif c == "'":
            end = char_end(i)
            blank(i, end)
            i = end
        else:
            i += 1
    return "".join(out)


def cs_types(text: str) -> list[tuple[str, list[str]]]:
    """The types a C# file declares: (full name the way .NET spells it, `Ns.Outer+Inner`, and the
    chain of type names, [Outer, Inner]). Generic types get their arity (`Box`1`)."""
    code = _cs_code(text)
    toks = [(m.group(0), m.end()) for m in re.finditer(r"@?\w+|[^\s\w]", code)]
    out: list[tuple[str, list[str]]] = []
    file_ns = ""
    stack: list[tuple[str, str]] = []  # ("ns" | "type" | "", name) per open brace
    pending: str | None = None  # a type whose body's brace comes next

    def declare(name: str) -> None:
        stack.append(("type", name))
        chain = [n for kind, n in stack if kind == "type"]
        ns = ".".join(filter(None, [file_ns] + [n for kind, n in stack if kind == "ns"]))
        out.append(((ns + "." if ns else "") + "+".join(chain), chain))

    i, n = 0, len(toks)
    while i < n:
        tok = toks[i][0]
        prev = toks[i - 1][0] if i else ""
        if tok == "namespace" and pending is None and prev != ".":
            j, name = i + 1, []
            while j < n and toks[j][0] not in ("{", ";"):
                name.append(toks[j][0])
                j += 1
            name = [t.lstrip("@") for t in name]  # `namespace @event`: the CLR's `event`
            if j < n and toks[j][0] == ";":
                file_ns = "".join(name)
            elif j < n:
                stack.append(("ns", "".join(name)))
            i = j + 1
            continue
        if tok in _KEYWORD_TYPE and pending is None and prev not in (".", ":", ","):
            j = i + 1
            if tok == "record" and j < n and toks[j][0] in ("class", "struct"):
                j += 1
            if j < n and _IDENT.fullmatch(toks[j][0]) and toks[j][0] not in _KEYWORD_TYPE:
                name, arity = toks[j][0].lstrip("@"), 0
                k = j + 1
                if k < n and toks[k][0] == "<":  # its type parameters: Name<T, U>
                    depth = 0
                    while k < n:
                        t = toks[k][0]
                        depth += (t == "<") - (t == ">")
                        if t == "," and depth == 1:
                            arity += 1
                        if depth == 0:
                            break
                        k += 1
                    arity += 1
                pending = f"{name}`{arity}" if arity else name
                i = j + 1
                continue
        if tok == "{":
            if pending is not None:
                declare(pending)
                pending = None
            else:
                stack.append(("", ""))
        elif tok == "}":
            if stack:
                stack.pop()
        elif tok == ";" and pending is not None:  # record Point(int X, int Y);
            declare(pending)
            stack.pop()
            pending = None
        i += 1
    return out


def source_index(repo_root: str) -> dict[str, list[tuple[str, list[str]]]]:
    """{full type name: [(repository-relative file, chain of type names)]}: every file declaring it
    (a partial class may be declared in several)."""
    index: dict[str, list[tuple[str, list[str]]]] = {}
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _CS_SKIP and not d.startswith("."))
        for f in sorted(filenames):
            if not f.endswith(".cs"):
                continue
            full = os.path.join(dirpath, f)
            try:
                with open(full, encoding="utf-8-sig", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            rel = os.path.relpath(full, repo_root).replace(os.sep, "/")
            for name, chain in cs_types(text):
                index.setdefault(name, []).append((rel, chain))
    return index


def test_id(index: dict[str, list[tuple[str, list[str]]]], cls: str, near: str = "") -> str | None:
    """A test class's runner id, `path/File.cs::Outer::Inner`: of the files declaring it, one in the
    test project's folder `near` (two projects may each have their own `Tests.UnitTest1`), else one
    it links from elsewhere (shared sources)."""
    places = index.get(cls)
    if not places:
        return None
    inside = near.rstrip("/") + "/" if near.strip("/.") else ""
    # in the project, then the file named after the class (DbContextTest.cs) over its partial parts
    # (DbContextTest.Services.cs)
    rel, chain = min(places, key=lambda p: (not p[0].startswith(inside),
                                            os.path.splitext(os.path.basename(p[0]))[0] != p[1][-1].split("`")[0], p))
    return "::".join([rel, *(c.split("`", 1)[0] for c in chain)])


# ── code that runs at build time ─────────────────────────────────────────────────────────
# A Roslyn source generator or analyzer runs inside the compiler: no test process runs its code, so
# no coverage names it, yet a change to it changes what every project using it compiles to.
_PROJECT_FILES = (".csproj", ".vbproj", ".fsproj")
_MSBUILD_FILES = _PROJECT_FILES + (".props", ".targets")
_ROSLYN_COMPONENT = re.compile(r"<IsRoslynComponent\b[^>]*>\s*true\s*</IsRoslynComponent>", re.I)
_PACKED_AS_ANALYZER = re.compile(r"""PackagePath\s*(?:=\s*["']|>\s*)analyzers[/\\]""", re.I)
# a reference, its metadata as attributes or as child elements
# (its body stops at the next reference: an unclosed one costs one scan, not one per reference after it)
_ANALYZER_REFERENCE = re.compile(r"<ProjectReference\b[^>]*?(?:/>|>(?:(?!<ProjectReference\b).)*?</ProjectReference\s*>)",
                                 re.I | re.S)
_AS_ANALYZER = re.compile(r"""OutputItemType\s*(?:=\s*["']|>\s*)Analyzer\b""", re.I)
_XML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_INCLUDE = re.compile(r"""\bInclude\s*=\s*["']([^"']+)["']""", re.I)
_COMPILE_LINK = re.compile(r"""<Compile\b[^>]*\bInclude\s*=\s*["']([^"']+)["']""", re.I)


def _msbuild_glob(pattern: str) -> re.Pattern:
    """An MSBuild item pattern as a regex: `**/` any folders (none too), `*` and `?` within one."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(pattern[i], re.escape(pattern[i])))
            i += 1
    return re.compile("".join(out), re.I)


def build_time_files(paths: list[str], read) -> tuple[set[str], set[str]]:
    """The build-time projects among a repository's files (`paths`, from its top; `read(path)` their
    text): (the project files, the source files outside their folders they compile in, `<Compile
    Include="../Shared/X.cs">`). A project is one when it says so (`<IsRoslynComponent>true`), when
    it packs its assembly as an analyzer (`PackagePath="analyzers/..."`), or when a project or an
    MSBuild file references it with `OutputItemType="Analyzer"` (matched by the referenced file's
    name: the path may go through MSBuild properties)."""
    projects = [p for p in paths if p.endswith(_PROJECT_FILES)]
    as_analyzer: set[str] = set()  # file names of projects referenced as analyzers
    texts: dict[str, str] = {}
    for p in paths:
        if not p.endswith(_MSBUILD_FILES):
            continue
        text = _XML_COMMENT.sub("", read(p) or "")  # a commented-out marker says nothing
        texts[p] = text
        for ref in _ANALYZER_REFERENCE.findall(text):
            if _AS_ANALYZER.search(ref) and (inc := _INCLUDE.search(ref)):
                for one in inc.group(1).split(";"):  # an item list
                    if one.strip():
                        as_analyzer.add(posixpath.basename(one.strip().replace("\\", "/")).lower())
    found, linked = set(), set()
    for p in projects:
        text = texts.get(p, "")
        if (_ROSLYN_COMPONENT.search(text) or _PACKED_AS_ANALYZER.search(text)
                or posixpath.basename(p).lower() in as_analyzer):
            found.add(p)
            here = posixpath.dirname(p)
            for items in _COMPILE_LINK.findall(text):
                for inc in items.split(";"):  # a list; a pattern (`../Shared/**/*.cs`) matched to the files
                    inc = inc.strip().replace("\\", "/")
                    if not inc or "$(" in inc or "@(" in inc:
                        continue
                    target = posixpath.normpath(posixpath.join(here, inc))
                    if any(ch in inc for ch in "*?"):
                        pattern = _msbuild_glob(target)
                        linked.update(f for f in paths if pattern.fullmatch(f))
                    else:
                        linked.add(target)
    return found, linked


def build_time_project(path: str, projects: set[str], all_projects: list[str], linked: set[str]) -> str | None:
    """The build-time project (`build_time_files`) `path` is compiled into, if any: the nearest
    project file above it, or one that links it in."""
    if path in linked:
        return path
    by_dir: dict[str, list[str]] = {}
    for p in all_projects:
        by_dir.setdefault(posixpath.dirname(p), []).append(p)
    d = posixpath.dirname(path)
    while True:
        if d in by_dir:
            hit = [p for p in by_dir[d] if p in projects]
            return hit[0] if hit else None
        if not d:
            return None
        d = posixpath.dirname(d)
