"""The fast Lean scanner: declarations, their names and ranges, and the names their bodies write."""

from __future__ import annotations

from auryn.ingestors.lean.scanner import parse_source


def _decls(src: str):
    return {d.name: d for d in parse_source(src.encode(), "M.lean").decls}


def test_declarations_are_named_by_their_namespaces():
    d = _decls(
        "namespace A.B\n"                       # 1
        "def f (n : Nat) : Nat := n\n"          # 2
        "theorem f_id : f 1 = 1 := rfl\n"       # 3
        "def Tree.size : Nat := 0\n"            # 4  a dotted name nests further
        "def _root_.top : Nat := 0\n"           # 5  `_root_` escapes the namespace
        "end A.B\n"                             # 6
        "structure S where\n  x : Nat\n"        # 7
    )
    assert set(d) == {"A.B.f", "A.B.f_id", "A.B.Tree.size", "top", "S"}
    assert (d["A.B.f_id"].kind, d["A.B.f"].kind, d["S"].kind) == ("theorem", "def", "structure")
    assert d["S"].namespace == "" and d["A.B.f"].namespace == "A.B"


def test_a_range_starts_at_the_doc_comment_and_runs_to_the_next_command():
    d = _decls(
        "/-- Doubles. -/\n"                     # 1
        "@[simp]\n"                             # 2
        "def double : Nat → Nat\n"              # 3
        "| 0 => 0\n"                            # 4  match arms at column 0 continue the declaration
        "| n + 1 => double n + 2\n"             # 5
        "termination_by n => n\n"               # 6
        "\n"
        "theorem t : True := trivial\n"         # 8
    )
    dbl = d["double"]
    assert (dbl.line_start, dbl.line_end, dbl.doc) == (1, 6, "Doubles.")
    assert (d["t"].line_start, d["t"].line_end) == (8, 8)


def test_modifiers_private_and_kinds():
    d = _decls(
        "private theorem hidden : True := trivial\n"
        "protected noncomputable def pd : Nat := 0\n"
        "class inductive C where\n  | a\n"
        "inductive T where\n  | leaf\n  | node (l r : T)\n"
        "abbrev Ab := Nat\n"
        "instance named : Inhabited Nat := ⟨0⟩\n"
        "instance : Inhabited Bool := ⟨true⟩\n"   # anonymous: Lean names it; the deep pass adds it
        "axiom ax : False\n"
    )
    assert set(d) == {"hidden", "pd", "C", "T", "Ab", "named", "ax"}
    assert d["hidden"].private and not d["pd"].private
    assert (d["C"].kind, d["T"].kind, d["Ab"].kind, d["named"].kind, d["ax"].kind) == \
        ("class", "inductive", "def", "instance", "axiom")  # a `class inductive` is a class, as Lean says
    # an inductive has only the constructors it lists (Lean gives a structure, not an inductive, `mk`)
    assert {"leaf", "node"} <= set(d["T"].members) and "mk" not in d["T"].members


def test_body_names_skip_comments_strings_and_field_access():
    d = _decls(
        "def g : Nat := 0\n"
        "def f (x : List Nat) : Nat :=\n"
        "  -- g in a comment\n"
        "  let s := \"g in a string\"\n"
        "  x.length + g + /- g -/ List.length x\n"
    )
    refs = [(r.name, r.line) for r in d["f"].refs]
    assert ("g", 5) in refs and ("List.length", 5) in refs
    assert not any(n == "g" and ln in (3, 4) for n, ln in refs)
    # `x.length` is field notation on the parameter `x`: neither it nor `length` is a reference
    assert not any(n in ("length", "x.length") or n.startswith("x.") for n, _ in refs)


def test_namespaces_sections_and_opens_are_scoped():
    rf = parse_source(
        b"namespace A\n"
        b"section\n"
        b"open B\n"
        b"def f : Nat := 0\n"
        b"end\n"
        b"def g : Nat := 0\n"
        b"end A\n"
        b"import X\n", "M.lean")
    d = {x.name: x for x in rf.decls}
    assert "B" in d["A.f"].opens and "A.B" in d["A.f"].opens
    assert d["A.g"].opens == [] and d["A.g"].namespace == "A"


# ---- review fixes: scopes, opens, binders, bodies, members --------------------------------------------

def test_modified_section_is_a_section():
    rf = parse_source(b"namespace A\nnoncomputable section\ndef f : Nat := 0\nend\ndef g : Nat := 0\nend A\n", "M.lean")
    assert [d.name for d in rf.decls] == ["A.f", "A.g"]  # `end` closed the section, not namespace A


def test_open_in_applies_to_the_next_command_only():
    rf = parse_source(b"open X in\ndef first := X.value\nopen Y in def same := 1\ndef later := value\n", "M.lean")
    d = {x.name: x for x in rf.decls}
    assert "X" in d["first"].opens and "Y" in d["same"].opens  # a declaration on the `in` line is read
    assert d["later"].opens == []


def test_restricted_opens_are_kept():
    rf = parse_source(b"open N hiding f g\nopen M (a)\nopen R renaming x \xe2\x86\x92 y\ndef k := 0\n", "M.lean")
    assert rf.decls[0].opens == ["N|-f,g", "M|+a", "R|=y:x"]


def test_parameters_and_local_binders_are_not_references():
    d = _decls(
        "def g : Nat := 0\n"
        "def f (g : Nat) {h} [inst : Inhabited Nat] : Nat :=\n"
        "  let k := g + h\n"
        "  (fun m => m + k) 1\n"
        "def t (xs : List Nat) : Nat := match xs with\n"
        "  | [] => 0\n"
        "  | y :: ys => y + t ys\n"
    )
    assert not {r.name for r in d["f"].refs} & {"g", "h", "k", "m", "inst"}
    assert not {r.name for r in d["t"].refs} & {"y", "ys", "xs"} and "t" in {r.name for r in d["t"].refs}


def test_a_literal_only_body_line_stays_in_the_declaration():
    d = _decls('def greeting : String :=\n  "hello"\n\ndef other : Nat := 0\n')
    assert d["greeting"].line_end == 2 and d["greeting"].source.endswith('"hello"')


def test_only_structures_get_mk_and_a_named_constructor_replaces_it():
    d = _decls("inductive T where\n  | leaf\nstructure P where\n  x : Nat\nstructure Q where\n  point ::\n  y : Nat\n")
    assert "mk" not in d["T"].members
    assert "mk" in d["P"].members
    assert "point" in d["Q"].members and "mk" not in d["Q"].members


def test_constructor_terms_and_tactic_operands_stay_references():
    """`⟨g, 0⟩` USES g (only a binding pattern binds); `induction n using customRec` uses customRec."""
    d = _decls(
        "def pair : Nat × Nat := ⟨g, 0⟩\n"
        "theorem t (n : Nat) : True := by\n  induction n using customRec\n  obtain ⟨a, b⟩ := h\n  exact ⟨myCtor, a⟩\n"
    )
    assert "g" in {r.name for r in d["pair"].refs}
    refs = {r.name for r in d["t"].refs}
    assert {"customRec", "myCtor"} <= refs and not {"a", "b", "n"} & refs


def test_long_binders_scan_in_linear_time():
    import time
    start = time.monotonic()
    parse_source(("def f := fun " + "a" * 20000 + "\n").encode(), "X.lean")
    parse_source(("theorem x : ∀ " + "b" * 20000 + " ∈ S, True := trivial\n").encode(), "Y.lean")
    assert time.monotonic() - start < 2


def test_tuple_binders_and_tactic_patterns():
    """Every name of a bracketed binder pattern is local (`fun ⟨a, b⟩`, `fun (x, y)`), and a tactic's pattern
    stops at the next tactic (`rcases h with h1 | h2  exact g` still uses g)."""
    d = _decls(
        "def snd : Nat × Nat → Nat := fun ⟨a, b⟩ => b\n"
        "def swap := fun (x, y) => (y, x)\n"
        "theorem t : True := by\n  rcases h with h1 | h2  exact g\n"
    )
    assert not {"a", "b"} & {r.name for r in d["snd"].refs}
    assert not {"x", "y"} & {r.name for r in d["swap"].refs}
    assert "g" in {r.name for r in d["t"].refs} and not {"h1", "h2"} & {r.name for r in d["t"].refs}


def test_binder_type_annotations_stay_references():
    d = _decls("def f := fun (x : Box) => x\ndef g := ∀ (n : Nat), n = n\n")
    assert "Box" in {r.name for r in d["f"].refs} and "x" not in {r.name for r in d["f"].refs}
    assert "Nat" in {r.name for r in d["g"].refs} and "n" not in {r.name for r in d["g"].refs}


def test_cons_pattern_in_a_binder_is_not_a_type():
    d = _decls("def tl := fun (x :: xs) => xs\n")
    assert not {"x", "xs"} & {r.name for r in d["tl"].refs}


# ---- #974: members declared on the header line -----------------------------------------------------------

def test_fields_and_constructors_on_the_header_line_are_members():
    d = _decls(
        "structure P where x : Nat\n"                       # a field after `where`
        "structure Q (α : Type) where mk' :: val : α\n"     # a named constructor, then a field
        "structure R where a b : Nat\n"                     # a field group
        "inductive C where | red | green\n"                 # constructors on one line
        "inductive D | yes | no\n"                          # ... without `where`
        "class K (α : Type) where op : α → α\n"
        "structure S (f : Nat → Nat) where\n  y : Nat\n"    # a binder's `:` before `where` is no field
    )
    assert {"mk", "x"} <= set(d["P"].members)
    assert {"mk'", "val"} <= set(d["Q"].members) and "mk" not in d["Q"].members
    assert {"a", "b"} <= set(d["R"].members)
    assert set(d["C"].members) == {"red", "green"}
    assert set(d["D"].members) == {"yes", "no"}
    assert "op" in d["K"].members
    assert set(d["S"].members) == {"mk", "y"}


def test_header_members_edge_cases():
    """Parenthesised fields after a named constructor; a structure's field-default `match` arms are not
    constructors; `|` inside a guillemet name is not a bar; a `deriving` line after inline constructors;
    a guillemet field name with a space stays one member."""
    d = _decls(
        "structure P where x :: (a : Nat) (b c : Int)\n"
        "structure Cfg where\n  n : Nat := match true with\n  | true => 1\n  | false => 0\n"
        "inductive «Foo|Bar» | ctor | other\n"
        "inductive D | yes | no\n  deriving Repr\n"
        "structure Q where\n  «field name» : Nat\n"
    )
    assert set(d["P"].members) == {"x", "a", "b", "c"}
    assert "true" not in d["Cfg"].members and "false" not in d["Cfg"].members
    assert set(d["Foo|Bar"].members) == {"ctor", "other"}
    assert set(d["D"].members) == {"yes", "no"}
    assert "field name" in d["Q"].members


def test_member_scan_ignores_type_binders_and_keeps_quoted_keywords():
    d = _decls(
        "structure P where x :: (f : (arg : Nat) → Bool) (g : Nat)\n"
        "structure S where\n  f :\n    (b : Nat) → Nat\n"
        "structure W where\n  «where» : Nat\n  «deriving» : Nat\n"
    )
    assert set(d["P"].members) == {"x", "f", "g"}  # not the field type's own binder `arg`
    assert "b" not in d["S"].members  # a type's continuation line is not a field group
    assert {"where", "deriving"} <= set(d["W"].members)  # quoted, they are names
