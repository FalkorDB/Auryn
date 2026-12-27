"""The .NET side of the `dotnet` runner (test_collect): two small programs, built here from the
sources in `dotnet/` with the SDK that builds the tests, and cached in `~/.auryn/cache/dotnet`:

  * the instrumenter -- rewrites the project's assemblies (Mono.Cecil, from NuGet) so that each
    method notes, when it starts, that it ran; it writes which source lines each method has;
  * the tracker -- a startup hook (`DOTNET_STARTUP_HOOKS`) the instrumented methods call, which
    writes the methods that ran when the process exits.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from auryn.core.home import home_dir

_SOURCES = Path(__file__).with_name("dotnet")


@dataclass
class Tools:
    dotnet: str          # the SDK's `dotnet`
    instrument: str      # the instrumenter's .dll, run with `dotnet exec`
    tracker: str         # the startup hook's .dll


def find_dotnet(env: dict[str, str]) -> str:
    """The `dotnet` the tests build with: on the runner's PATH, else in $DOTNET_ROOT."""
    found = shutil.which("dotnet", path=env.get("PATH"))
    if not found and env.get("DOTNET_ROOT"):
        exe = os.path.join(env["DOTNET_ROOT"], "dotnet" + (".exe" if os.name == "nt" else ""))
        found = exe if os.path.exists(exe) else None
    if not found:
        raise ValueError("no `dotnet` on PATH or in $DOTNET_ROOT: the dotnet runner needs the SDK the tests build with")
    return found


def tools(env: dict[str, str], log=lambda msg: None) -> Tools:
    """Both programs, built once per version of their sources and per SDK, then cached."""
    dotnet = find_dotnet(env)
    sdk = subprocess.run([dotnet, "--version"], capture_output=True, text=True, env=env, timeout=120)
    if sdk.returncode != 0:
        raise ValueError(f"`{dotnet} --version` failed: {(sdk.stderr or sdk.stdout).strip()[-1000:]}")
    sources = sorted(p for p in _SOURCES.rglob("*") if p.suffix in (".cs", ".csproj"))
    digest = hashlib.sha256(sdk.stdout.strip().encode())
    for f in sources:
        digest.update(f.relative_to(_SOURCES).as_posix().encode() + b"\0" + f.read_bytes())
    built = home_dir() / "cache" / "dotnet" / f"build-{digest.hexdigest()[:16]}"
    instrument = built / "instrument" / "Auryn.Coverage.Instrument.dll"
    tracker = built / "tracker" / "Auryn.Coverage.Tracker.dll"
    if not (instrument.exists() and tracker.exists()):
        log(f"  building Auryn's .NET instrumenter with {dotnet} (SDK {sdk.stdout.strip()})")
        _build(built, dotnet, env)
    return Tools(dotnet=dotnet, instrument=str(instrument), tracker=str(tracker))


def _build(dest: Path, dotnet: str, env: dict[str, str]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        src = Path(tmp) / "src"
        shutil.copytree(_SOURCES, src, ignore=shutil.ignore_patterns("bin", "obj", "__pycache__"))
        # outside the repository: none of its Directory.Build.props, global.json or NuGet.config applies
        (src / "Directory.Build.props").write_text("<Project />\n")
        (src / "Directory.Build.targets").write_text("<Project />\n")
        out = Path(tmp) / "out"
        build_env = {**env, "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
                     "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1"}
        for name, project in (("tracker", "Tracker/Auryn.Coverage.Tracker.csproj"),
                              ("instrument", "Instrument/Auryn.Coverage.Instrument.csproj")):
            res = subprocess.run([dotnet, "build", str(src / project), "-c", "Release", "-o", str(out / name),
                                  "-nologo", "-v:q"], capture_output=True, text=True, env=build_env, cwd=src,
                                 timeout=900)
            if res.returncode != 0:
                raise ValueError(f"couldn't build Auryn's .NET {name}: {(res.stdout + res.stderr).strip()[-2000:]}")
        try:
            os.replace(out, dest)  # another run may have built it first: theirs is the same
        except OSError:
            if not (dest / "instrument" / "Auryn.Coverage.Instrument.dll").exists():
                raise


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
        if case.find("skipped") is not None:
            out.skipped.add(method)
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


def load_manifest(path: str) -> tuple[list[str], list[list[int]]]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data["docs"], data["probes"]


def read_hits(folder: str) -> set[int] | None:
    """The probe ids the processes that wrote to `folder` ran; None when none wrote."""
    files = [f for f in os.listdir(folder) if f.endswith(".hits")] if os.path.isdir(folder) else []
    if not files:
        return None
    ids: set[int] = set()
    for f in files:
        data = Path(folder, f).read_bytes()
        ids.update(struct.unpack(f"<{len(data) // 4}i", data[:len(data) // 4 * 4]))
    return ids


def lines_of(ids: set[int], docs: list[str], probes: list[list[int]]) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    for i in ids:
        if 0 <= i < len(probes):
            p = probes[i]
            out.setdefault(docs[p[0]], set()).update(p[1:])
    return out


def restore(backups: str) -> None:
    """Puts back every file the instrumenter replaced (its backups.txt), last first."""
    index = os.path.join(backups, "backups.txt")
    if not os.path.exists(index):
        return
    with open(index, encoding="utf-8") as fh:
        pairs = [ln.rstrip("\n").split("\t") for ln in fh if "\t" in ln]
    for backup, original in reversed(pairs):
        shutil.copyfile(backup, original)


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
