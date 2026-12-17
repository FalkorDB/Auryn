"""The Java side of the JUnit runner (test_collect's `maven` and `gradle` kinds): JaCoCo's agent, which
records what the tests execute, and Auryn's own small jars, built here from the sources in `junit/`:

  * the agent jar -- a JUnit Platform listener that saves JaCoCo's data after each test, and a filter
    that runs only the tests asked for. Both register through META-INF/services, so the build needs
    no change: the jar only has to be on the test JVM's class path, as a `-javaagent:`;
  * the analysis jar -- reads those sessions and the project's class files and writes each test's
    executed lines (JaCoCo's analyzer, in a JVM of its own, never on the tests' class path).

JaCoCo, ASM and the JUnit Platform API (to compile against) come from Maven Central, pinned by
version and SHA-256, into `~/.auryn/cache/junit`. The project's own JDK compiles Auryn's sources,
for Java 8, so the jars load in whatever JVM runs the tests.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from auryn.core.home import home_dir

_CENTRAL = "https://repo1.maven.org/maven2/"
_SOURCES = Path(__file__).with_name("junit")

# (Maven Central path, SHA-256)
_JARS = {
    "jacocoagent": ("org/jacoco/org.jacoco.agent/0.8.16/org.jacoco.agent-0.8.16-runtime.jar",
                    "37ae2f374ad77e85c59c6e5b46565226c3ac3cb460ac19de0bcb844ac2f43e33"),
    "jacococore": ("org/jacoco/org.jacoco.core/0.8.16/org.jacoco.core-0.8.16.jar",
                   "5d2db23c5d698e5645f47f07d1b6019ccd03e15cc933d60d1d4e798ac6bd1f84"),
    "asm": ("org/ow2/asm/asm/9.11.1/asm-9.11.1.jar",
            "ae4e6e10d59d0a1500317764b21881ad883f8550e33c66e6142f7032c6fb566c"),
    "asmcommons": ("org/ow2/asm/asm-commons/9.11.1/asm-commons-9.11.1.jar",
                   "6a5095ec53726156a78b2cd2efd45bc4e877754eca7c234f61224a53d6bfa661"),
    "asmtree": ("org/ow2/asm/asm-tree/9.11.1/asm-tree-9.11.1.jar",
                "2b15c3c1b288a9fad3bb2cd6d988ba9521554914ed1f2a2029141fa3f483154a"),
    # compile-time only: the tests' own JUnit Platform (1.8 or later) is the one that runs
    "launcher": ("org/junit/platform/junit-platform-launcher/1.8.2/junit-platform-launcher-1.8.2.jar",
                 "822156409fd83e682e4c5199b3460054299b538a058c2c6d0f5c9b6a5bdb7594"),
    "engine": ("org/junit/platform/junit-platform-engine/1.8.2/junit-platform-engine-1.8.2.jar",
               "0b7d000f8c3e8e5f7d6b819649936e7b9938314e87c8f983805218ea57567e59"),
    "commons": ("org/junit/platform/junit-platform-commons/1.8.2/junit-platform-commons-1.8.2.jar",
                "d2e015fca7130e79af2f4608dc54415e4b10b592d77333decb4b1a274c185050"),
    "opentest4j": ("org/opentest4j/opentest4j/1.2.0/opentest4j-1.2.0.jar",
                   "58812de60898d976fb81ef3b62da05c6604c18fd4a249f5044282479fc286af2"),
    "apiguardian": ("org/apiguardian/apiguardian-api/1.1.2/apiguardian-api-1.1.2.jar",
                    "b509448ac506d607319f182537f0b35d71007582ec741832a1f111e5b5b70b38"),
}
_AGENT_CLASSES = ("Agent", "Listener", "Keep", "Ids", "Wrap")  # Rec: in rec.jar, on the bootstrap path


@dataclass
class Tools:
    java: str                # the JDK's java, to run the analysis
    jacoco_agent: str        # -javaagent: for the tests' JVM
    auryn_agent: str         # -javaagent: for the tests' JVM
    analyze_classpath: list[str]


def tools(env: dict[str, str], log=lambda msg: None) -> Tools:
    """Everything the runner needs, fetched and built once per version and JDK, then cached."""
    cache = home_dir() / "cache" / "junit"
    jars = {name: str(_fetch(cache, path, sha, log)) for name, (path, sha) in _JARS.items()}
    javac, java = _jdk(env, "javac"), _jdk(env, "java")
    major = _major(javac, env)
    sources = sorted((_SOURCES / "auryn" / "junit").glob("*.java"))
    digest = hashlib.sha256()
    for f in sources + sorted((_SOURCES / "META-INF" / "services").iterdir()):
        digest.update(f.name.encode() + b"\0" + f.read_bytes())
    built = cache / f"build-{digest.hexdigest()[:16]}-java{major}"
    if not (built / "agent.jar").exists():
        log(f"  building Auryn's JUnit jars with {javac} (Java {major})")
        _build(built, javac, major, sources, jars, env)
    return Tools(java=java, jacoco_agent=jars["jacocoagent"], auryn_agent=str(built / "agent.jar"),
                 analyze_classpath=[str(built / "analyze.jar"), jars["jacococore"], jars["asm"],
                                    jars["asmcommons"], jars["asmtree"]])


def _fetch(cache: Path, path: str, sha: str, log) -> Path:
    dest = cache / "jars" / path.rsplit("/", 1)[1]
    if dest.exists() and _sha256(dest) == sha:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    log(f"  downloading {dest.name}")
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        try:
            with urllib.request.urlopen(_CENTRAL + path, timeout=60) as resp:
                shutil.copyfileobj(resp, tmp)
            tmp.close()
            got = _sha256(Path(tmp.name))
            if got != sha:
                raise ValueError(f"{dest.name}: SHA-256 {got}, expected {sha}")
            os.replace(tmp.name, dest)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
    return dest


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _jdk(env: dict[str, str], tool: str) -> str:
    home = env.get("JAVA_HOME")
    if home:
        exe = os.path.join(home, "bin", tool + (".exe" if os.name == "nt" else ""))
        if os.path.exists(exe):
            return exe
    found = shutil.which(tool, path=env.get("PATH"))
    if not found:
        raise ValueError(f"no `{tool}` on PATH or in $JAVA_HOME: the JUnit runner needs the JDK the tests build with")
    return found


def _major(javac: str, env: dict[str, str]) -> int:
    res = subprocess.run([javac, "-version"], capture_output=True, text=True, env=env, timeout=60)
    m = re.search(r"javac (\d+)(?:\.(\d+))?", res.stdout + res.stderr)
    if not m:
        raise ValueError(f"can't tell the version of {javac}: {(res.stdout + res.stderr).strip()}")
    first = int(m.group(1))
    return int(m.group(2) or 8) if first == 1 else first  # javac 1.8.0_402 -> 8


def _build(dest: Path, javac: str, major: int, sources: list[Path], jars: dict[str, str], env) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        classes = Path(tmp) / "classes"
        classes.mkdir()
        target = ["--release", "8"] if major >= 9 else ["-source", "8", "-target", "8"]
        cp = os.pathsep.join(jars[k] for k in ("launcher", "engine", "commons", "opentest4j", "apiguardian",
                                               "jacocoagent", "jacococore", "asm", "asmcommons", "asmtree"))
        res = subprocess.run([javac, *target, "-nowarn", "-Xlint:-options", "-encoding", "UTF-8", "-d", str(classes),
                              "-cp", cp, *map(str, sources)], capture_output=True, text=True, env=env, timeout=300)
        if res.returncode != 0:
            raise ValueError(f"couldn't compile Auryn's JUnit sources: {(res.stderr or res.stdout).strip()[-2000:]}")
        out = Path(tmp) / "out"
        out.mkdir()
        with zipfile.ZipFile(out / "agent.jar", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nPremain-Class: auryn.junit.Agent\r\n\r\n")
            for svc in sorted((_SOURCES / "META-INF" / "services").iterdir()):
                z.write(svc, f"META-INF/services/{svc.name}")
            for f in sorted((classes / "auryn" / "junit").iterdir()):
                if f.stem.split("$")[0] in _AGENT_CLASSES:
                    z.write(f, f"auryn/junit/{f.name}")
        with zipfile.ZipFile(out / "rec.jar", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n\r\n")
            z.write(classes / "auryn" / "junit" / "Rec.class", "auryn/junit/Rec.class")
        with zipfile.ZipFile(out / "analyze.jar", "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted((classes / "auryn" / "junit").iterdir()):
                if f.stem.split("$")[0] == "Analyze":
                    z.write(f, f"auryn/junit/{f.name}")
        try:
            os.replace(out, dest)  # another run may have built it first: theirs is the same
        except OSError:
            if not (dest / "agent.jar").exists():
                raise
