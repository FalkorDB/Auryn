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


def evaluate(dotnet: str, project: str, cwd: str, env: dict[str, str]) -> App:
    """The test application a project builds and the arguments `dotnet test` gives it
    (`TestingPlatformCommandLineArguments`: a filter of the project's, an exit code it ignores)."""
    res = subprocess.run([dotnet, "msbuild", project, "-nologo", "-getProperty:TargetPath",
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
        raise ValueError(f"{project} builds for {several}: a test project with one target framework is supported")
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


def parse_listing(text: str) -> dict[str, set[str]]:
    """{class: methods} from `--list-tests`: one display name with its class per indented line,
    up to the discovery summary."""
    out: dict[str, set[str]] = {}
    for line in text.splitlines():
        line = _ANSI.sub("", line).rstrip("\r")
        if line.lstrip().startswith(("Test discovery summary", "Test run summary")):
            break
        if not line.startswith("  ") or line.startswith("   ") or not line.strip() or _SUMMARY_LINE.match(line):
            continue
        got = test_name(line)
        if not got:  # its class unknown, it could never be selected
            raise ValueError(f"test `{line.strip()}` isn't named Class.Method (a custom DisplayName?): not supported")
        out.setdefault(got[0], set()).add(got[1])
    return out


@dataclass
class Outcomes:
    ran: set[str]         # methods that ran (passed or failed)
    failed: set[str]
    skipped: set[str]
    secs: float
    reasons: dict[str, set[str]] = field(default_factory=dict)  # skipped method -> the reasons it gave


# A test attribute that skips its method wherever it runs: xUnit's `Skip = "..."` (on [Fact], [Theory]
# and their subclasses, such as [ConditionalFact]), NUnit's and MSTest's [Ignore("...")] / [Ignore].
# Such a test never runs anywhere, so it leaves its class's coverage whole. A skip decided at run
# time (`Assert.Skip`, `Skip.If`, a [SkippableFact], a condition attribute, a platform filter) is not
# one: elsewhere the test may run.
_ATTRS_THEN_METHOD = re.compile(
    r"((?:\[[^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*\]\s*)+)"         # one or more attribute lists
    r"(?:(?:public|protected|internal|private|static|virtual|override|async|sealed|new|unsafe|extern)\s+)+"
    r"[\w<>\[\],.?() ]*?\b(\w+)\s*(?:<[^>()]*>)?\s*\(")         # return type, the method's name
_STRING = r'(?:@"((?:[^"]|"")*)"|"((?:[^"\\]|\\.)*)")'  # verbatim, or regular
_STATIC_SKIP = re.compile(r'\bSkip\s*=\s*' + _STRING)
_IGNORE = re.compile(r'\[(?:[^\]]*,\s*)?Ignore(?:Attribute)?\s*(\(\s*(?:' + _STRING + r')?[^)]*\))?\s*[,\]]')


def _unquote(verbatim: str, regular: str) -> str:
    return verbatim.replace('""', '"') if verbatim else re.sub(r'\\(.)', r'\1', regular)


def static_skips(root: str) -> dict[str, set[str]]:
    """Method name -> the reasons a static skip attribute gives it, in any C# file under `root`
    ("" for an [Ignore] with none). A skipped test counts as statically skipped only when its name
    and the reason it reported both match one of these."""
    out: dict[str, set[str]] = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("bin", "obj", ".git", "node_modules") and not d.startswith(".")]
        for name in files:
            if not name.endswith(".cs"):
                continue
            try:
                with open(os.path.join(folder, name), encoding="utf-8-sig", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if "Skip" not in text and "Ignore" not in text:
                continue
            for m in _ATTRS_THEN_METHOD.finditer(text):
                attrs, method = m.group(1), m.group(2)
                reasons = {_unquote(v, r) for v, r in _STATIC_SKIP.findall(attrs)}
                reasons |= {_unquote(v, r) for _, v, r in _IGNORE.findall(attrs)}
                if reasons:
                    out.setdefault(method, set()).update(reasons)
    return out


def statically_skipped(outcomes: Outcomes, static: dict[str, set[str]]) -> set[str]:
    """The methods `outcomes` skipped whose every reported reason is a static skip of a method of
    that name: what they skipped skips everywhere (a whole test, or a theory's `InlineData` case)."""
    out = set()
    for method in outcomes.skipped:
        given = outcomes.reasons.get(method) or {""}
        known = static.get(method, set())
        if known and given <= known:
            out.add(method)
    return out


def read_junit(path: str) -> Outcomes | None:
    """A JUnit XML report's methods by outcome (xUnit's --report-xunit-junit)."""
    out = Outcomes(set(), set(), set(), 0.0)
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:  # cut short (a timeout, a crash): no report
        return None
    for case in root.iter("testcase"):
        got = test_name(case.get("name") or "", case.get("classname"))
        if not got:
            continue
        method = got[1]
        try:
            out.secs += float(case.get("time") or 0)
        except ValueError:
            pass
        skipped = case.find("skipped")
        if skipped is not None:
            out.skipped.add(method)
            reason = (skipped.get("message") or skipped.text or "").strip()
            out.reasons.setdefault(method, set()).add(reason)
            continue
        out.ran.add(method)
        if case.find("failure") is not None or case.find("error") is not None:
            out.failed.add(method)
    return out  # (a theory with a case skipped and one run is in both)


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
