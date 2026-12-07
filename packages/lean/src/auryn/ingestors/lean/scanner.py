"""The fast Lean pass: a line scanner, no grammar. Lean's commands start at column 0 and a declaration's body is
everything up to the next column-0 command, so names, kinds, line ranges, namespaces and `open`s are read off
the column-0 lines alone; the body is then scanned for identifiers, which resolution.py binds by name.

Comments and string/char literals are blanked first (newlines kept, so every line number survives), with the
doc comment (`/-- .. -/`) kept aside for the declaration it precedes. What the scanner cannot see -- anonymous
instances, `deriving`-generated instances, notation and macros -- the deep pass (Lean itself) adds."""

from __future__ import annotations

import re

from auryn.ingestors.lean.raw_model import RawDecl, RawFile, RawRef

# A Lean identifier component: a guillemet-quoted name, or a letter/`_` then letters, digits, `_`, `'`, `!`, `?`,
# subscripts. Dotted components form one name (`List.map`, `Foo.bar_ok`).
_ATOM = r"(?:«[^»\n]*»|[^\W\d][\w'!?₀-₉ₐ-ₜᵢ-ᵪ]*)"
_NAME = re.compile(rf"@?({_ATOM}(?:\.{_ATOM})*)")

_DECL_KEYWORDS = {
    "theorem": "theorem", "lemma": "theorem", "def": "def", "abbrev": "def", "instance": "instance",
    "opaque": "opaque", "axiom": "axiom", "structure": "structure", "class": "class", "inductive": "inductive",
}
_MODIFIERS = {"private", "protected", "noncomputable", "partial", "unsafe", "nonrec", "scoped", "local", "public"}
# Column-0 words that start a new command (so end the declaration before them). Anything else at column 0 --
# `| pat => ..` match arms, `termination_by`, `decreasing_by`, `deriving`, `where` -- continues the declaration.
_COMMANDS = set(_DECL_KEYWORDS) | _MODIFIERS | {
    "namespace", "section", "end", "open", "variable", "universe", "set_option", "mutual", "import", "example",
    "attribute", "macro", "macro_rules", "syntax", "notation", "infix", "infixl", "infixr", "prefix", "postfix",
    "elab", "elab_rules", "omit", "include", "initialization", "builtin_initialize", "export", "deriving instance",
    "@[", "#eval", "#check", "#print", "#reduce", "#guard", "#exit", "#synth", "#lint", "/--", "/-!", "declare_syntax_cat",
}
_KEYWORDS = {
    "fun", "λ", "let", "have", "show", "from", "by", "at", "with", "match", "if", "then", "else", "do", "return",
    "in", "for", "unless", "where", "deriving", "calc", "Type", "Sort", "Prop", "forall", "exists", "this", "true",
    "false", "termination_by", "decreasing_by", "mut", "try", "catch", "finally", "break", "continue", "open",
    "rfl", "simp", "omega", "decide", "exact", "intro", "intros", "cases", "induction", "rw", "unfold", "apply",
    "constructor", "refine", "use", "obtain", "rcases", "subst", "split", "next", "case", "all_goals", "any_goals",
    "first", "repeat", "contradiction", "assumption", "trivial", "exfalso", "specialize", "generalize", "change",
    "calc", "conv", "ext", "funext", "congr", "linarith", "norm_num", "simp_all", "dsimp", "simpa", "exacts",
    "native_decide", "nofun", "nomatch", "sorry", "admit", "only", "using", "generalizing", "motive",
}


def _strip(source: str) -> tuple[str, dict[int, tuple[int, str]]]:
    """`source` with comments, strings and char literals blanked to spaces (newlines kept), and the doc
    comments -- (0-based first line, text) -- by the 0-based line they close on."""
    out = list(source)
    docs: dict[int, tuple[int, str]] = {}
    i, n, line = 0, len(source), 0

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = source[i]
        if c == "\n":
            line += 1
            i += 1
        elif source.startswith("--", i):
            j = source.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif source.startswith("/-", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if source.startswith("/-", j):
                    depth, j = depth + 1, j + 2
                elif source.startswith("-/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if source.startswith("/--", i) and not source.startswith("/--/", i):
                end_line = line + source.count("\n", i, j)
                docs[end_line] = (line, source[i + 3:max(i + 3, j - 2)].strip())
            line += source.count("\n", i, j)
            blank(i, j)
            i = j
        elif c == '"':
            j = i + 1
            while j < n and source[j] != '"':
                j += 2 if source[j] == "\\" else 1
            j = min(n, j + 1)
            line += source.count("\n", i, j)
            blank(i, j)
            i = j
        elif c == "'" and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] in "_'!?.")):
            m = re.match(r"'(?:\\.[^']*|[^'\\\n])'", source[i:i + 12])
            if m:
                blank(i, i + m.end())
                i += m.end()
            else:
                i += 1
        else:
            i += 1
    return "".join(out), docs


def _first_word(line: str) -> str:
    if line.startswith("@["):
        return "@["
    if line.startswith("#"):
        return line.split(None, 1)[0]
    if line.startswith("deriving instance"):
        return "deriving instance"
    m = re.match(r"[^\s(:\[{]+", line)
    return m.group(0) if m else ""


def _skip_attributes(text: str) -> str:
    """Drop leading `@[..]` attribute groups (brackets may nest: `@[simp, grind =]`)."""
    text = text.lstrip()
    while text.startswith("@["):
        depth, k = 0, 1
        for k in range(1, len(text)):
            if text[k] == "[":
                depth += 1
            elif text[k] == "]":
                depth -= 1
                if depth == 0:
                    break
        text = text[k + 1:].lstrip()
    return text


def parse_source(source: bytes, path: str) -> RawFile:
    text = source.decode("utf-8", errors="replace")
    stripped, docs = _strip(text)
    lines = stripped.split("\n")
    raw_lines = text.split("\n")
    rf = RawFile(path=path, text_lines=raw_lines)

    # Each scope: (kind, namespace parts it adds, opens made in it). The file starts in the root namespace.
    scopes: list[tuple[str, list[str], list[str]]] = [("file", [], [])]

    def namespace() -> list[str]:
        return [p for _, parts, _ in scopes for p in parts]

    def opens() -> list[str]:
        return [o for _, _, os_ in scopes for o in os_]

    # Column-0 command lines: where each declaration ends.
    starts = [i for i, ln in enumerate(lines) if ln[:1].strip() and _first_word(ln) in _COMMANDS]
    pending_attr_line: int | None = None
    for idx, i in enumerate(starts):
        ln = lines[i]
        word = _first_word(ln)
        nxt = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        if word == "import":
            rf.imports.extend(w for w in ln.split()[1:] if w != "runtime")
            continue
        if word == "namespace":
            parts = ln.split()[1].split(".") if len(ln.split()) > 1 else []
            scopes.append(("namespace", parts, []))
            continue
        if word == "section":
            scopes.append(("section", [], []))
            continue
        if word == "mutual":
            scopes.append(("mutual", [], []))
            continue
        if word == "end":
            if len(scopes) > 1:
                scopes.pop()
            continue
        if word == "open":
            body = " ".join(lines[i:nxt]).split(None, 1)[1] if len(ln.split()) > 1 else ""
            body = re.sub(r"\b(in|hiding|renaming|scoped)\b.*", "", body)
            body = re.sub(r"\(.*?\)", "", body)
            cur = ".".join(namespace())
            for name in body.split():
                scopes[-1][2].append(name)
                if cur:
                    scopes[-1][2].append(f"{cur}.{name}")
            continue
        if word == "@[" and not _skip_attributes(" ".join(lines[i:nxt])).strip():
            pending_attr_line = pending_attr_line if pending_attr_line is not None else i
            continue  # a standalone attribute line: it belongs to the declaration below
        header = _skip_attributes(" ".join(lines[i:min(nxt, i + 3)]))
        toks = header.split()
        private = False
        while toks and toks[0] in _MODIFIERS:
            private = private or toks[0] == "private"
            toks = toks[1:]
        if not toks or toks[0] not in _DECL_KEYWORDS:
            pending_attr_line = None
            continue
        kw = toks[0]
        kind = _DECL_KEYWORDS[kw]
        rest = header.split(kw, 1)[1] if kw in header else ""
        if kw == "class" and rest.lstrip().startswith("inductive"):
            rest = rest.lstrip()[len("inductive"):]
        if kw == "instance":
            rest = re.sub(r"^\s*\(priority\s*:=[^)]*\)", "", rest)
        m = _NAME.match(rest.lstrip())
        if m is None or (kw == "instance" and not re.match(rf"\s*{re.escape(m.group(1))}\s*[^\s.]", rest + " ")):
            pending_attr_line = None
            continue  # an anonymous instance: Lean names it (`instFooBar`); the deep pass adds it
        if kw == "instance" and rest.lstrip().startswith(":"):
            pending_attr_line = None
            continue
        written = m.group(1).replace("«", "").replace("»", "")
        if written.startswith("_root_."):
            full = written[len("_root_."):]
        else:
            full = ".".join(namespace() + [written])
        end = nxt - 1
        while end > i and not lines[end].strip():
            end -= 1
        first = pending_attr_line if pending_attr_line is not None else i
        doc = ""
        if first - 1 in docs:  # the doc comment right above: Lean's declaration range starts there
            first, doc = docs[first - 1]
        decl = RawDecl(name=full, kind=kind, private=private, line_start=first + 1, line_end=end + 1,
                       namespace=".".join(namespace()), opens=list(opens()), doc=doc,
                       source="\n".join(raw_lines[first:end + 1]))
        # The body's references: every free identifier, with its line (the declared name itself resolves to
        # the declaration, and resolution drops self-references).
        for k in range(i, end + 1):
            seg = lines[k]
            for rm in _NAME.finditer(seg):
                start = rm.start()
                if start and (seg[start - 1].isalnum() or seg[start - 1] in "_'.!?"):
                    continue  # mid-token (`x.foo` field access, `h.1`): not a free name
                tok = rm.group(1)
                if tok in _KEYWORDS or tok.split(".")[0] in _KEYWORDS:
                    continue
                decl.refs.append(RawRef(name=tok.replace("«", "").replace("»", ""), line=k + 1))
        if kind in ("structure", "class", "inductive"):
            decl.members = _members(lines, i, end)
        rf.decls.append(decl)
        pending_attr_line = None
    return rf


def _members(lines: list[str], start: int, end: int) -> list[str]:
    """The constructor and field names a structure/class/inductive declares (`| leaf : ..`, `  key : Nat`,
    `  mk ::`), so a reference to `T.leaf` or `T.key` reads as a use of `T`."""
    out = ["mk"]
    for k in range(start, end + 1):
        ln = lines[k]
        m = re.match(rf"\s*\|\s*({_ATOM})", ln)
        if m:
            out.append(m.group(1))
            continue
        m = re.match(rf"\s+({_ATOM}(?:\s+{_ATOM})*)\s*:(?!=)", ln)
        if m and k > start:
            out.extend(m.group(1).split())
        m = re.match(rf"\s+({_ATOM})\s*::", ln)
        if m:
            out.append(m.group(1))
    return out
