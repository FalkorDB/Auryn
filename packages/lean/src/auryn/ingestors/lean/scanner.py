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
    "conv", "ext", "funext", "congr", "linarith", "norm_num", "simp_all", "dsimp", "simpa", "exacts",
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
    command_opens: list[str] = []  # `open X in`: opens for the NEXT command only
    for idx, i in enumerate(starts):
        ln = lines[i]
        word = _first_word(ln)
        nxt = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        # `noncomputable section` / `private section` (modifiers before a scope command) is a section.
        toks0 = ln.split()
        while len(toks0) > 1 and toks0[0] in _MODIFIERS and toks0[1] in _MODIFIERS | {"section", "namespace"}:
            toks0 = toks0[1:]
        if toks0 and toks0[0] == "section" and word in _MODIFIERS:
            word = "section"
        local_opens, command_opens = command_opens, []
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
            m_in = re.search(r"\bin\b", body)
            entries = _open_entries(body[:m_in.start()] if m_in else body, ".".join(namespace()))
            if not m_in:
                scopes[-1][2].extend(entries)
                continue
            # `open X in <command>`: X is open for that one command only. When the command is on the same
            # line, scan it here (its column-0 line is this `open` line, which `starts` already consumed).
            command_opens = local_opens + entries
            after = ln[ln.find(" in ", ln.find("open")) + 4:] if " in " in ln else ""
            if after.strip():
                pad = " " * (len(ln) - len(after))
                lines[i] = pad + after  # blank the `open .. in` prefix, keep columns
                lines[i] = lines[i].lstrip()  # the command now starts at column 0
                ln, word = lines[i], _first_word(lines[i])
                local_opens, command_opens = command_opens, []
            else:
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
        while end > i and not lines[end].strip() and not _literal_only(raw_lines[end]):
            end -= 1
        first = pending_attr_line if pending_attr_line is not None else i
        doc = ""
        if first - 1 in docs:  # the doc comment right above: Lean's declaration range starts there
            first, doc = docs[first - 1]
        decl = RawDecl(name=full, kind=kind, private=private, line_start=first + 1, line_end=end + 1,
                       namespace=".".join(namespace()), opens=list(opens()) + local_opens, doc=doc,
                       source="\n".join(raw_lines[first:end + 1]))
        # The body's references: every free identifier, with its line (the declared name itself resolves to
        # the declaration, and resolution drops self-references). A name the declaration binds locally -- a
        # parameter, a `fun`/`let`/`have`/`intro` variable, a pattern variable -- is not a reference, nor is
        # a field access on one (`x.length`).
        local = _local_names(lines[i:end + 1])
        for k in range(i, end + 1):
            seg = lines[k]
            for rm in _NAME.finditer(seg):
                start = rm.start()
                if start and (seg[start - 1].isalnum() or seg[start - 1] in "_'.!?"):
                    continue  # mid-token (`x.foo` field access, `h.1`): not a free name
                tok = rm.group(1)
                if tok in _KEYWORDS or tok.split(".")[0] in _KEYWORDS or tok.split(".")[0] in local:
                    continue
                decl.refs.append(RawRef(name=tok.replace("«", "").replace("»", ""), line=k + 1))
        if kind in ("structure", "class", "inductive"):
            decl.members = _members(lines, i, end, kind)
        rf.decls.append(decl)
        pending_attr_line = None
    return rf


def _atoms(text: str) -> list[str]:
    """Identifiers in `text`, a guillemet name (`«field name»`) kept whole and unquoted. A BARE `where` /
    `deriving` is syntax, not a name; quoted (`«where»`) it is a name and is kept."""
    return [t.replace("«", "").replace("»", "") for t in re.findall(_ATOM, text)
            if t not in ("where", "deriving")]


def _ctor_bars(text: str) -> list[str]:
    """Constructor names after `|` separators (`| leaf | node`, not `||`), ignoring a `|` inside a guillemet
    name (`«Foo|Bar»`)."""
    masked = re.sub(r"«[^»\n]*»", lambda m: m.group(0).replace("|", "\x00"), text)
    return [n.replace("\x00", "|").replace("«", "").replace("»", "")
            for n in re.findall(rf"(?<!\|)\|(?!\|)\s*({_ATOM})", masked)]


def _field_names(tail: str, groups: bool = True) -> list[str]:
    """Field names at the start of `tail`: `a b : T`, or (when `groups`) parenthesised binders
    `(a : Nat) (b c : T)` -- each LEADING, balanced group's names before its top-level `:` (so a field type's
    own binder, `(f : (arg : Nat) → Bool)`, adds `f` only)."""
    t = tail.lstrip()
    if t.startswith("("):
        if not groups:
            return []
        names: list[str] = []
        while t.startswith("("):
            depth, close = 0, len(t)
            for i, ch in enumerate(t):
                depth += ch == "("
                depth -= ch == ")"
                if depth == 0:
                    close = i
                    break
            inner = t[1:close]
            depth, colon = 0, None
            for i, ch in enumerate(inner):
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth -= 1
                elif ch == ":" and depth == 0 and inner[i + 1:i + 2] != "=":
                    colon = i
                    break
            if colon is not None:
                names.extend(_atoms(inner[:colon]))
            t = t[close + 1:].lstrip()
        return names
    m = re.match(rf"({_ATOM}(?:\s+{_ATOM})*)\s*:(?!=)", t)
    return _atoms(m.group(1)) if m else []


def _members(lines: list[str], start: int, end: int, kind: str) -> list[str]:
    """The constructor and field names a structure/class/inductive declares (`| leaf : ..`, `  key : Nat`,
    `  mk ::`), so a reference to `T.leaf` or `T.key` reads as a use of `T`. A structure or class has the
    constructor `mk` unless it names its own (`point ::`); an inductive has only the constructors it lists.
    Members may also follow the header on its own line: `structure P where x : Nat`, `inductive C | a | b`.
    `|` constructor bars count only for an inductive-style type: in a structure they are a field default's
    `match` arms, not members."""
    out: list[str] = []
    named_ctor = False
    bars = kind != "structure"
    header_end = start  # the line holding `where`, if the header runs onto later lines
    while header_end < end and not re.search(r"\bwhere\b", lines[header_end]) and \
            not re.match(rf"\s*(?:\||{_ATOM}\s*::|{_ATOM}(?:\s+{_ATOM})*\s*:(?!=))", lines[header_end + 1]):
        header_end += 1
    head = re.split(r"\bwhere\b", lines[header_end], maxsplit=1)
    if len(head) == 2:  # what follows `where` on the header line
        tail = head[1]
        m = re.match(rf"\s*({_ATOM})\s*::", tail)
        if m:
            out.extend(_atoms(m.group(1)))
            named_ctor = True
            tail = tail[m.end():]
        out.extend(_field_names(tail))
        if bars:
            out.extend(_ctor_bars(tail))
    elif kind == "inductive":  # `inductive D | yes | no`: constructors after the signature, which may span
        out.extend(_ctor_bars(" ".join(lines[start:header_end + 1])))  # lines (`deriving Repr` follows)
    for k in range(header_end + 1, end + 1):
        ln = lines[k]
        if re.match(r"\s*\|", ln):
            if bars:
                out.extend(_ctor_bars(ln))
            continue
        m = re.match(rf"\s+({_ATOM})\s*::", ln)
        if m:
            out.extend(_atoms(m.group(1)))
            named_ctor = True
            out.extend(_field_names(ln[m.end():]))
            continue
        if ln[:1].isspace():
            # an indented line starting with `(` is a type's continuation (`f :` then `(b : Nat) → Nat`), not
            # a field group -- groups are read only right after `ctor ::` or on the header line
            out.extend(_field_names(ln, groups=False))
    if kind in ("structure", "class") and not named_ctor:
        out.insert(0, "mk")
    return list(dict.fromkeys(out))


def _literal_only(raw_line: str) -> bool:
    """A body line whose only content is a string/char literal (blanked by `_strip`, yet part of the body)."""
    code = raw_line.split("--", 1)[0]
    return '"' in code or "'" in code.strip()[:1]


# An `open` clause: `open A B`, `open A hiding x y`, `open A (x y)`, `open A renaming x → y`.
def _open_entries(body: str, cur: str) -> list[str]:
    """The open entries for an `open` command's text (before any `in`), each also tried relative to the current
    namespace (`cur`). A restricted open is encoded for `binding.scopes_for`: `A` (everything), `A|-x,y`
    (`hiding`), `A|+x,y` (only `(x y)`), `A|=y:x` (`renaming x → y`: `y` means `A.x`)."""
    body = re.sub(r"\bscoped\b", " ", body).strip()
    entries: list[str] = []
    m = re.match(r"(\S+)\s+hiding\s+(.*)", body)
    if m:
        entries = [f"{m.group(1)}|-{','.join(m.group(2).split())}"]
    elif (m := re.match(r"(\S+)\s+renaming\s+(.*)", body)):
        pairs = re.findall(rf"({_ATOM})\s*(?:→|->)\s*({_ATOM})", m.group(2))
        entries = [f"{m.group(1)}|=" + ",".join(f"{new}:{old}" for old, new in pairs)] if pairs else []
    elif (m := re.match(r"(\S+)\s*\(([^)]*)\)", body)):
        entries = [f"{m.group(1)}|+{','.join(m.group(2).split())}"]
    else:
        entries = body.split()
    out: list[str] = []
    for e in entries:
        out.append(e)
        if cur:
            out.append(f"{cur}.{e}")
    return out


_IDENT = rf"(?:{_ATOM})"
_BINDER_GROUP = re.compile(rf"[(\{{⦃\[]\s*((?:{_IDENT}\s+)*{_IDENT})\s*:(?!=)")  # (x y : T) {{x : T}} [i : C]
_IMPLICIT_BARE = re.compile(rf"[{{⦃]\s*((?:{_IDENT}\s+)*{_IDENT})\s*[}}⦄]")  # {{x y}}
# A binder keyword; its binders run to the first `=>`/`↦`/`,`/`:`/`∈` OUTSIDE brackets (`_binder_span`),
# so `fun ⟨a, b⟩ =>` and `fun (x, y) =>` keep every name -- a linear scan, no regex backtracking.
_LEAD_BINDERS = re.compile(r"(?:\bfun\b|λ|∀|∃|\bforall\b|\bexists\b|Π|Σ)")
_OPEN, _CLOSE = "(⟨[{⦃", ")⟩]}⦄"


def _binder_span(text: str, i: int) -> str:
    """The binder text after a binder keyword ending at `i`: up to the first `=>`, `↦`, `,`, `:`, `∈` or
    newline at bracket depth 0."""
    depth, j, n = 0, i, len(text)
    while j < n:
        ch = text[j]
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and (ch in ",:∈↦\n" or text.startswith("=>", j)):
            break
        j += 1
    return text[i:j]
# `let x`, `let ⟨a, b⟩`, `have h`, `let rec f`, `let mut x`, `for x in`.
_LET_LIKE = re.compile(r"\b(?:let(?:\s+rec|\s+mut)?|have|for)\s+(⟨[^⟩\n]*⟩|[^\s:=(]+)")
# Tactics that INTRODUCE names, and only the part of the line that names them: `intro a b`, `rintro ⟨a, b⟩`,
# `obtain ⟨a, b⟩ := ..`, `rcases h with ⟨a, b⟩`, `case tag a b =>`, `next a b =>`. (`induction n using r`,
# `cases h` name no binders -- Lean 4 binds those in `| ctor a b =>` arms, read below.)
_TACTIC_NAMES = (
    re.compile(r"\b(?:intro|intros|rintro)\b([^\n:=|]*)"),
    re.compile(r"\bobtain\s+([^:=\n]*)"),
    re.compile(r"\brcases\b[^\n;]*?\bwith\b([^\n;]*)"),
    re.compile(r"\bcase\s+\S+\s+([^=\n]*)=>"),
    re.compile(r"\bnext\s+([^=\n]*)=>"),
)
_MATCH_ARM = re.compile(r"^\s*\|([^=\n]*)=>")


def _binder_names(span: str) -> list[str]:
    """The names a binder span binds: every identifier except a bracketed group's type annotation (`(x y : T)`
    binds x, y -- never T; `⟨a, b⟩` binds a, b)."""
    kept: list[str] = []
    depth, skip_to, i, n = 0, None, 0, len(span)
    while i < n:
        ch = span[i]
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            if skip_to is not None and depth == skip_to:
                skip_to = None
            depth = max(0, depth - 1)
        elif ch == ":" and depth and skip_to is None and span[i + 1:i + 2] != ":" and span[i - 1:i] != ":":
            skip_to = depth  # the rest of this group is its type (`::` is the cons pattern, not a type)
        if skip_to is None:
            kept.append(ch)
        else:
            kept.append(" ")
        i += 1
    return re.findall(_IDENT, "".join(kept))


def _pattern_names(text: str) -> list[str]:
    """The names a tactic's binding pattern introduces, in order, stopping at the first tactic keyword (a
    pattern never contains one: `rcases h with h1 | h2  exact g` binds h1, h2 -- not g)."""
    names = []
    for w in re.findall(_IDENT, text):
        if w in _KEYWORDS:
            break
        names.append(w)
    return names


def _local_names(body_lines: list[str]) -> set[str]:
    """The names a declaration binds locally (best-effort, over its comment/string-blanked lines): parameters
    and binder groups, `fun`/`λ`/`∀`/`∃` variables, `let`/`have`/`for` names, tactic-introduced names, and
    pattern variables in `| .. =>` match arms -- binding PATTERNS only: an anonymous-constructor term
    `⟨g, 0⟩` uses `g`, it doesn't bind it. Used to keep a parameter `g` from binding a global `g`."""
    text = "\n".join(body_lines)
    out: set[str] = set()
    for rx in (_BINDER_GROUP, _IMPLICIT_BARE):
        for m in rx.finditer(text):
            out.update(m.group(1).split())
    for m in _LEAD_BINDERS.finditer(text):
        out.update(_binder_names(_binder_span(text, m.end())))
    for m in _LET_LIKE.finditer(text):
        out.update(re.findall(_IDENT, m.group(1)))
    for rx in _TACTIC_NAMES:
        for m in rx.finditer(text):
            out.update(_pattern_names(m.group(1)))
    for ln in body_lines:
        m = _MATCH_ARM.match(ln)
        if m:
            for pm in re.finditer(rf"(^|[^.\w]){_IDENT}", m.group(1)):
                w = pm.group(0).lstrip(" ,(⟨[|")
                if w and w[0].islower() and not w.startswith("."):
                    out.add(w)
    return {w for w in out if w not in _KEYWORDS and w != "_"}
