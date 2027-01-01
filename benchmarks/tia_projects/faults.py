"""Faults for the safety half of the replay: a function made to fail, as its first statement."""
from __future__ import annotations

import ast
import random
import re

# a method, not a constructor (nothing may come before its super() call): so a type comes before the name
_JAVA = re.compile(r"^\s+(?:(?:public|protected|private|static|final|synchronized)\s+)*"
                   r"(?!(?:public|protected|private|static|final|synchronized|new|return|else|throw)\b)"
                   r"[\w<@][\w<>\[\],.?@ ]*\s+\w+\([^;={}]*\)\s*(?:throws [\w, .]+)?\{\s*$")
_NOT_A_TYPE = re.compile(r"\b(class|interface|enum|record|if|for|while|switch|catch|try|synchronized\s*\()")
TESTS = re.compile(r"(^|/)(tests?|testing|testdata|docs?|examples?|benchmarks?|profiling|scripts)(/|$)|(^|/)(test_[^/]*|conftest)\.py$"
                   r"|_test\.(py|go)$|src/test/")


def places(path: str, text: str) -> list[tuple[int, str]]:
    """(line to insert before, 1-based; the failing statement) for each function the file defines."""
    lines = text.split("\n")
    out = []
    if path.endswith(".py"):
        for f in ast.walk(ast.parse(text)):
            if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = f.body[1:] if ast.get_docstring(f, clean=False) is not None else f.body
            if not body or body[0].lineno == f.lineno or isinstance(body[0], ast.Expr) and body[0].value.__class__ is ast.Constant:
                continue   # a one-liner, or a stub (`...`)
            first = min([body[0].lineno, *(d.lineno for d in getattr(body[0], "decorator_list", []))])
            out.append((first, " " * body[0].col_offset + 'raise RuntimeError("fault")'))
    elif path.endswith(".go"):
        out = [(i + 2, '\tpanic("fault")') for i, line in enumerate(lines)
               if line.startswith("func ") and line.endswith("{") and not re.match(r"func (init|main)\(", line)]
    elif path.endswith(".java"):
        out = [(i + 2, '        if (true) throw new IllegalStateException("fault");') for i, line in enumerate(lines)
               if _JAVA.match(line) and not _NOT_A_TYPE.search(line)]
    return out


def insert(text: str, at: int, statement: str) -> str:
    lines = text.split("\n")
    return "\n".join([*lines[:at - 1], statement, *lines[at - 1:]])


def pick(files: dict[str, str], n: int, seed: str) -> list[tuple[str, int, str]]:
    """`n` faults over the files, the same ones each time, no file twice before each had one."""
    rng = random.Random(seed)
    by = {p: ps for p, t in sorted(files.items()) if not TESTS.search(p) and (ps := places(p, t))}
    for ps in by.values():
        rng.shuffle(ps)
    out: list[tuple[str, int, str]] = []
    while len(out) < n and any(by.values()):
        order = [p for p in by if by[p]]
        rng.shuffle(order)
        out += [(p, *by[p].pop()) for p in order[:n - len(out)]]
    return out
