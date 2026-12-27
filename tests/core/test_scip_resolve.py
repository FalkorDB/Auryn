"""The shared SCIP -> CALLS resolver (`core.scip_resolve`), driven at the core level with a synthetic
`index.scip` built by a tiny in-test encoder -- no indexer toolchain, no language fixture. This pins the
language-agnostic gate behavior the per-language deep passes rely on: the line-precise `require_call_site`
gate (a reference is a call only on a line that has a syntactic call of that name) versus the coarser
`require_syntactic_call` name gate. Each language's own deep test covers its CallableLocation bridge
against a real captured index."""

from __future__ import annotations

from dataclasses import replace

from auryn.core.deep_sync import should_drop_name_edge
from auryn.core.graph_model import GraphEdge
from auryn.core.scip_resolve import CallableLocation, _simple_name, resolve_calls

# -- a minimal SCIP protobuf encoder (inverse of core.scip's reader) -----------------------------
# Mirrors the wire layout core.scip decodes: Index.documents(2) / Document{relative_path(1),
# occurrences(2)} / Occurrence{range(1) packed [line,startCol,endCol], symbol(2), symbol_roles(3)}.


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _len_field(field_num: int, payload: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(payload)) + payload


def _varint_field(field_num: int, value: int) -> bytes:
    return _varint((field_num << 3) | 0) + _varint(value)


def _occ(symbol: str, line0: int, *, is_def: bool = False, col: int = 0) -> bytes:
    packed = _varint(line0) + _varint(col) + _varint(0)  # [line, startCol, endCol]
    body = _len_field(1, packed) + _len_field(2, symbol.encode())
    if is_def:
        body += _varint_field(3, 0x1)  # SYMBOL_ROLE_DEFINITION
    return body


def _sym_info(symbol: str, implements: list[str] = ()) -> bytes:
    # SymbolInformation{symbol(1), relationships(4)} with each relationship flagged is_implementation(3).
    body = _len_field(1, symbol.encode())
    for impl in implements:
        rel = _len_field(1, impl.encode()) + _varint_field(3, 0x1)  # Relationship{symbol(1), is_implementation(3)}
        body += _len_field(4, rel)
    return body


def _index(path: str, occs: list[bytes], symbols: list[bytes] = ()) -> bytes:
    doc = _len_field(1, path.encode()) + b"".join(_len_field(2, o) for o in occs)
    doc += b"".join(_len_field(3, s) for s in symbols)  # Document.symbols(3)
    return _len_field(2, doc)


def _term(name: str, owner: str, pkg_path: str = "") -> str:
    # an interface-method TERM descriptor -- `<owner>#<name>.` (ends `.`, not `).`); shares its shape with a
    # struct field, so it maps to a location only when that location set is_interface_method.
    return f"scip x pkg v {pkg_path}{owner}#{name}."


def _sym(name: str, pkg_path: str = "") -> str:
    # a callable descriptor -- ends `).`; pkg_path lets two symbols share a simple name (`dup` vs `sub/dup`)
    return f"scip x pkg v {pkg_path}{name}()."


_FILE = "src/m.ts"


def _loc(node_id: str, name: str, line_start: int, line_end: int,
         sites: set[tuple[str, int]] = frozenset(),
         cols: set[tuple[int, int]] = frozenset()) -> CallableLocation:
    return CallableLocation(node_id, "Function", _FILE, line_start, line_end, name,
                            frozenset(n for n, _ in sites), frozenset(sites), frozenset(cols))


def _edges(locations: list[CallableLocation], occs: list[bytes], **kw) -> set[tuple[str, str]]:
    return {(e.from_key["id"], e.to_key["id"])
            for e in resolve_calls(_index(_FILE, occs), locations, **kw).edges}


def test_declaration_ranges_distinguish_same_line_definitions_and_callers():
    left = replace(_loc("left", "same", 1, 1), source_range=((0, 0), (0, 20)))
    right = replace(_loc("right", "same", 1, 1), source_range=((0, 30), (0, 50)))
    caller = replace(_loc("caller", "caller", 2, 2), source_range=((1, 0), (1, 30)))
    occurrences = [
        _occ(_sym("same", "left/"), 0, is_def=True, col=3),
        _occ(_sym("same", "right/"), 0, is_def=True, col=33),
        _occ(_sym("caller"), 1, is_def=True, col=3),
        _occ(_sym("same", "right/"), 1, col=20),
        _occ(_sym("same", "left/"), 1, col=30),  # declaration end, outside the caller
    ]
    assert _edges([left, right, caller], occurrences) == {("caller", "right")}


def test_conflicting_definition_of_a_positioned_symbol_remains_ambiguous():
    target = replace(_loc("target", "target", 1, 1), source_range=((0, 0), (0, 20)))
    same_line_sibling = replace(_loc("sibling", "target", 1, 1), source_range=((0, 30), (0, 50)))
    caller = replace(_loc("caller", "caller", 2, 2), source_range=((1, 0), (1, 30)))
    other = replace(target, id="other", rel_path="src/other.rs")
    other_doc = _index(other.rel_path, [_occ(_sym("target"), 0, is_def=True, col=3)])
    locations = [target, same_line_sibling, caller, other]
    for duplicates in ((3, 25), (25, 3), (3, 33)):
        occurrences = [_occ(_sym("target"), 0, is_def=True, col=col) for col in duplicates]
        occurrences += [_occ(_sym("caller"), 1, is_def=True, col=3), _occ(_sym("target"), 1, col=20)]
        conflicting_doc = _index(_FILE, occurrences)
        for index in (conflicting_doc, other_doc + conflicting_doc, conflicting_doc + other_doc):
            result = resolve_calls(index, locations)
            assert not result.edges
            assert result.covered_ids == {"caller"}
            assert result.metrics["ambiguous"] == 1
            assert result.seen_by_caller == {}


def test_positioned_definitions_keep_existing_cross_document_routing():
    old = _loc("old", "target", 1, 1)
    other = replace(old, id="other", rel_path="src/other.rs")
    caller = _loc("caller", "caller", 2, 2)
    definition = _occ(_sym("target"), 0, is_def=True, col=3)
    index = _index(_FILE, [definition, _occ(_sym("target"), 1, col=20)])
    index += _index(other.rel_path, [definition])
    positions = [
        replace(old, source_range=((0, 0), (0, 20))),
        replace(other, source_range=((0, 0), (0, 20))),
        replace(caller, source_range=((1, 0), (1, 30))),
    ]
    baseline = resolve_calls(index, [old, other, caller]).edges
    assert [(edge.from_key["id"], edge.to_key["id"]) for edge in baseline] == [("caller", "other")]
    assert resolve_calls(index, positions).edges == baseline


def test_overlapping_positioned_definitions_veto_cross_document_match():
    target = replace(_loc("target", "target", 1, 1), source_range=((0, 0), (0, 20)))
    sibling = replace(target, id="sibling", source_range=((0, 10), (0, 25)))
    other = replace(target, id="other", rel_path="src/other.rs")
    caller = replace(_loc("caller", "caller", 2, 2), source_range=((1, 0), (1, 30)))
    other_doc = _index(other.rel_path, [_occ(_sym("target"), 0, is_def=True, col=3)])
    locations = [target, sibling, other, caller]
    # Column 15 matches both declarations. Column 30 has no declaration anchor.
    for column, expected in ((15, []), (30, [("caller", "other")])):
        doc = _index(_FILE, [
            _occ(_sym("target"), 0, is_def=True, col=column),
            _occ(_sym("caller"), 1, is_def=True, col=3),
            _occ(_sym("target"), 1, col=20),
        ])
        for index in (doc + other_doc, other_doc + doc):
            result = resolve_calls(index, locations)
            assert [(edge.from_key["id"], edge.to_key["id"]) for edge in result.edges] == expected


def test_positioned_pins_that_disagree_across_documents_remain_ambiguous():
    # Each document holds two same-line `target` declarations, and the one SCIP symbol's column pins a
    # DIFFERENT one in each. Neither per-line set conflicts, so without a cross-document check the last
    # document would win and reversing the order would flip the call target.
    a_left = replace(_loc("a_left", "target", 1, 1), source_range=((0, 0), (0, 20)))
    a_right = replace(_loc("a_right", "target", 1, 1), source_range=((0, 30), (0, 50)))
    b_left = replace(a_left, id="b_left", rel_path="src/other.rs")
    b_right = replace(a_right, id="b_right", rel_path="src/other.rs")
    caller = replace(_loc("caller", "caller", 2, 2), source_range=((1, 0), (1, 30)))
    doc_a = _index(_FILE, [
        _occ(_sym("target"), 0, is_def=True, col=3),  # pins a_left
        _occ(_sym("caller"), 1, is_def=True, col=3),
        _occ(_sym("target"), 1, col=20),
    ])
    doc_b = _index(b_left.rel_path, [_occ(_sym("target"), 0, is_def=True, col=33)])  # pins b_right
    for index in (doc_a + doc_b, doc_b + doc_a):
        result = resolve_calls(index, [a_left, a_right, b_left, b_right, caller])
        assert not result.edges
        assert result.metrics["ambiguous"] == 1


def test_a_column_pin_and_a_line_match_that_disagree_do_not_depend_on_document_order():
    # One document pins `target` by column among two same-line candidates; another holds a single line-only
    # match. They select different ids, so the symbol stays ambiguous in BOTH document orders.
    a_left = replace(_loc("a_left", "target", 1, 1), source_range=((0, 0), (0, 20)))
    a_right = replace(_loc("a_right", "target", 1, 1), source_range=((0, 30), (0, 50)))
    single = replace(_loc("single", "target", 1, 1), rel_path="src/other.rs")
    caller = replace(_loc("caller", "caller", 2, 2), source_range=((1, 0), (1, 30)))
    doc_a = _index(_FILE, [
        _occ(_sym("target"), 0, is_def=True, col=3),  # pins a_left
        _occ(_sym("caller"), 1, is_def=True, col=3),
        _occ(_sym("target"), 1, col=20),
    ])
    doc_b = _index(single.rel_path, [_occ(_sym("target"), 0, is_def=True, col=3)])  # line-only: single
    for index in (doc_a + doc_b, doc_b + doc_a):
        result = resolve_calls(index, [a_left, a_right, single, caller])
        assert not result.edges
        assert result.metrics["ambiguous"] == 1


def test_require_call_site_keeps_real_calls_and_filters_value_references():
    # `caller` calls `target()` on line 3 and references `other` as a value on line 10 (never called).
    caller = _loc("caller", "caller", 1, 12, {("target", 3)})
    target = _loc("target", "target", 20, 21)
    other = _loc("other", "other", 30, 31)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("target"), 2),            # line 3 -- real call
        _occ(_sym("other"), 9),             # line 10 -- `return other`, a value use
        _occ(_sym("target"), 19, is_def=True),
        _occ(_sym("other"), 29, is_def=True),
    ]
    locs = [caller, target, other]
    assert _edges(locs, occs, require_call_site=True) == {("caller", "target")}
    # the baseline the gate fixes: ungated, the value reference becomes a spurious edge
    assert _edges(locs, occs) == {("caller", "target"), ("caller", "other")}


def test_require_call_site_does_not_emit_a_function_valued_argument_as_a_call():
    # `callback(helper)` on line 5: the fast parse records the CALL `callback`, and `helper` is a value
    # argument. SCIP reports both on line 5 -> `callback` is the call, `helper` must NOT become an edge.
    caller = _loc("caller", "caller", 1, 10, {("callback", 5)})
    callback = _loc("callback", "callback", 20, 21)
    helper = _loc("helper", "helper", 30, 31)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("callback"), 4),          # line 5 -- the call
        _occ(_sym("helper"), 4),            # line 5 -- a function-valued argument, not a call
        _occ(_sym("callback"), 19, is_def=True),
        _occ(_sym("helper"), 29, is_def=True),
    ]
    pairs = _edges([caller, callback, helper], occs, require_call_site=True)
    assert ("caller", "callback") in pairs      # the real call
    assert ("caller", "helper") not in pairs     # the value argument -- not a call


def test_require_call_site_is_stricter_than_the_body_wide_name_gate():
    # `caller` calls `dup` (-> dupA) on line 4, and references a DIFFERENT same-named `dup` (-> dupB) as a
    # value on line 8. The body-wide name gate admits both (the name `dup` is called somewhere); the
    # line-precise gate admits only the real call -- line 8 has no `dup` call site.
    caller = _loc("caller", "caller", 1, 10, {("dup", 4)})
    dup_a = _loc("dupA", "dup", 20, 21)
    dup_b = _loc("dupB", "dup", 30, 31)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("dup"), 3),                       # line 4 -- real call -> dupA
        _occ(_sym("dup", "sub/"), 7),               # line 8 -- value use of a same-named dupB
        _occ(_sym("dup"), 19, is_def=True),
        _occ(_sym("dup", "sub/"), 29, is_def=True),
    ]
    locs = [caller, dup_a, dup_b]
    assert _edges(locs, occs, require_call_site=True) == {("caller", "dupA")}
    assert _edges(locs, occs, require_syntactic_call=True) == {("caller", "dupA"), ("caller", "dupB")}


def test_require_call_site_needs_every_call_site_line_recorded():
    # A call to `target` only on line 8. If the fast parse recorded that site's line, the SCIP reference on
    # line 8 resolves; if a name-only dedup had dropped it (keeping only an earlier line), it would be lost.
    target = _loc("target", "target", 20, 21)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("target"), 7),            # line 8 -- the call
        _occ(_sym("target"), 19, is_def=True),
    ]
    recorded = _loc("caller", "caller", 1, 12, {("target", 8)})
    assert _edges([recorded, target], occs, require_call_site=True) == {("caller", "target")}
    dropped = _loc("caller", "caller", 1, 12, {("target", 3)})  # the site's real line 8 was lost
    assert _edges([dropped, target], occs, require_call_site=True) == set()


def test_require_call_site_does_not_record_a_gated_value_reference_as_seen():
    # `seen_by_caller` drives which fast name-edges the overlay DROPS. A value use of `run` (resolved by
    # SCIP to an in-source method, but on a line with no `run` call site) must NOT enter seen_by_caller --
    # otherwise the overlay would delete the caller's fast `run` edge with no deep replacement.
    caller = _loc("caller", "caller", 1, 10, set())  # records NO call sites
    run = _loc("run", "run", 20, 21)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("run"), 4),               # line 5 -- `const m = obj.run` value use, not a call
        _occ(_sym("run"), 19, is_def=True),
    ]
    deep = resolve_calls(_index(_FILE, occs), [caller, run], require_call_site=True)
    assert deep.edges == []
    assert "run" not in deep.seen_by_caller.get("caller", set())


def test_resolve_calls_is_empty_without_matching_locations():
    assert resolve_calls(_index(_FILE, [_occ(_sym("x"), 0)]), []).edges == []


def test_excluded_reference_ranges_preserve_union_and_half_open_boundaries():
    caller = CallableLocation("caller", "Function", _FILE, 1, 6, "caller", frozenset(),
                              excluded_reference_ranges=(
                                  ((2, 7), (2, 10)),  # overlaps the next range
                                  ((2, 3), (2, 8)),
                                  ((2, 4), (2, 5)),   # contained in the previous range
                                  ((2, 3), (2, 8)),   # duplicate
                                  ((2, 10), (3, 2)),  # adjacent, extending to the next line
                                  ((3, 4), (3, 8)),   # disjoint, with a same-line end
                              ))
    positions = {
        "before": (2, 2), "start": (2, 3), "contained_tail": (2, 6), "overlap": (2, 9),
        "adjacent": (2, 10), "next_line": (3, 1), "gap": (3, 2), "second_start": (3, 4),
        "after": (3, 8),
    }
    occs = [_occ(_sym("caller"), 0, is_def=True)]
    occs.extend(_occ(_sym(name), line, col=col) for name, (line, col) in positions.items())
    deep = resolve_calls(_index(_FILE, occs), [caller])
    assert deep.seen_by_caller == {"caller": {"before", "gap", "after"}}
    assert deep.metrics["external"] == 3


# -- column-precise gate (call_cols): aliased calls + same-line disambiguation (#802 v2) ----------

def test_column_precise_resolves_an_aliased_call_that_line_precise_cannot():
    # `import {real as alias}; alias()` -- the fast parse recorded the call as `alias`, scip-ts names the
    # occurrence `real` at `alias`'s position. (name, line) can never match; (line, col) position does.
    real = _loc("real", "real", 20, 25)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("real"), 2, col=5),       # line 3, col 5 -- the aliased call site, symbol named `real`
        _occ(_sym("real"), 19, is_def=True),
    ]
    # column-precise: the fast call site's position (3, 5) matches the occurrence -> edge to the real symbol.
    with_cols = _loc("caller", "caller", 1, 10, sites={("alias", 3)}, cols={(3, 5, "alias")})
    assert _edges([with_cols, real], occs, require_call_site=True) == {("caller", "real")}
    # line-precise only (no columns recorded): (real, 3) is not in called_sites={("alias",3)} -> no edge.
    no_cols = _loc("caller", "caller", 1, 10, sites={("alias", 3)})
    assert _edges([no_cols, real], occs, require_call_site=True) == set()


def test_column_precise_marks_the_fast_name_seen_so_the_overlay_drops_the_wrong_alias_edge():
    # An aliased call resolves to `real`, but the fast pass guessed a same-named function `alias` (e.g. in
    # another module). seen_by_caller must record the FAST name `alias` (not SCIP's `real`), so the overlay
    # drops that wrong fast edge -- else it survives beside the correct deep edge.
    real = _loc("real", "real", 20, 25)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("real"), 2, col=5),       # line 3, col 5 -- the aliased call, symbol named `real`
        _occ(_sym("real"), 19, is_def=True),
    ]
    caller = _loc("caller", "caller", 1, 10, sites={("alias", 3)}, cols={(3, 5, "alias")})
    deep = resolve_calls(_index(_FILE, occs), [caller, real], require_call_site=True)
    assert {(e.from_key["id"], e.to_key["id"]) for e in deep.edges} == {("caller", "real")}
    assert deep.seen_by_caller["caller"] == {"alias"}  # the FAST name, so should_drop retires the alias edge


def test_column_precise_splits_a_call_from_a_same_line_value_reference():
    # `a.run(); return b.run` on one line, where a and b have different types -> two DIFFERENT `run` symbols.
    # Only the call (a.run, col 5) is a recorded call site; the value reference (b.run, col 20) is not.
    a_run = _loc("a_run", "run", 20, 21)
    b_run = _loc("b_run", "run", 30, 31)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("run", "A/"), 2, col=5),    # line 3, col 5 -- the call a.run()
        _occ(_sym("run", "B/"), 2, col=20),   # line 3, col 20 -- the value reference b.run
        _occ(_sym("run", "A/"), 19, is_def=True),
        _occ(_sym("run", "B/"), 29, is_def=True),
    ]
    # column-precise: only (3, 5) is a call site -> the b.run value reference at col 20 is dropped.
    with_cols = _loc("caller", "caller", 1, 10, sites={("run", 3)}, cols={(3, 5, "run")})
    assert _edges([with_cols, a_run, b_run], occs, require_call_site=True) == {("caller", "a_run")}
    # line-precise only: (run, 3) in called_sites passes BOTH refs -> the value reference spuriously resolves.
    no_cols = _loc("caller", "caller", 1, 10, sites={("run", 3)})
    assert _edges([no_cols, a_run, b_run], occs, require_call_site=True) == {("caller", "a_run"), ("caller", "b_run")}


# -- method-level IMPLEMENTS (emit_implements): the interface-dispatch reachability bridge ---------

def _iface_loc(node_id: str, name: str, line_start: int, line_end: int) -> CallableLocation:
    # a flagged interface-method SPEC location -- the only shape the interface side of an implements pair maps
    return CallableLocation(node_id, "Method", _FILE, line_start, line_end, name,
                            frozenset(), is_interface_method=True)


def _impl_edges(locations, occs, symbols, **kw):
    dc = resolve_calls(_index(_FILE, occs, symbols), locations, emit_implements=True, **kw)
    return {(e.rel_type, e.from_key["id"], e.to_key["id"]) for e in dc.impl_edges}


def test_emit_implements_bridges_a_concrete_method_to_its_interface_method():
    # `Impl#Render().` is_implementation of `Iface#Render.`: both map to a location (the interface spec is
    # flagged), so a concrete -> interface IMPLEMENTS edge is emitted -- the bridge reachability crosses when
    # an interface-dispatched call resolves only to the bodiless interface spec.
    iface = _iface_loc("iface.Render", "Render", 2, 2)
    concrete = _loc("impl.Render", "Render", 10, 12)
    occs = [
        _occ(_term("Render", "Iface"), 1, is_def=True),     # interface spec def, line 2 (flagged loc)
        _occ(_sym("Render", "Impl#"), 9, is_def=True),      # concrete method def, line 10
    ]
    symbols = [_sym_info(_sym("Render", "Impl#"), implements=[_term("Render", "Iface")])]
    assert _impl_edges([iface, concrete], occs, symbols) == {
        ("IMPLEMENTS", "impl.Render", "iface.Render")}


def test_emit_implements_skips_a_type_level_pair_whose_symbols_are_not_callables():
    # scip-go ALSO reports a type-level `Impl#` is_implementation `Iface#` pair. Types aren't callables, so
    # neither maps to a location -> no edge (the method-level pair is the only one that bridges dispatch).
    iface = _iface_loc("iface.Render", "Render", 2, 2)
    concrete = _loc("impl.Render", "Render", 10, 12)
    occs = [
        _occ(_term("Render", "Iface"), 1, is_def=True),
        _occ(_sym("Render", "Impl#"), 9, is_def=True),
    ]
    symbols = [_sym_info("scip x pkg v Impl#", implements=["scip x pkg v Iface#"])]  # TYPE-level pair
    assert _impl_edges([iface, concrete], occs, symbols) == set()


def test_emit_implements_is_a_no_op_for_a_language_that_does_not_flag_interface_methods():
    # Without a flagged interface-method location, the interface-term symbol maps to nothing, so the pair is
    # dropped -- scoping method-level IMPLEMENTS to Go (the only flagging language) by construction.
    concrete = _loc("impl.Render", "Render", 10, 12)          # a plain (unflagged) location
    unflagged_iface = _loc("iface.Render", "Render", 2, 2)    # NOT is_interface_method
    occs = [
        _occ(_term("Render", "Iface"), 1, is_def=True),
        _occ(_sym("Render", "Impl#"), 9, is_def=True),
    ]
    symbols = [_sym_info(_sym("Render", "Impl#"), implements=[_term("Render", "Iface")])]
    assert _impl_edges([unflagged_iface, concrete], occs, symbols) == set()


def test_emit_implements_defaults_off():
    # The opt-in is off by default: the Go deep pass passes emit_implements=True; other languages don't, and
    # must see no impl_edges even when the index carries implementation relationships.
    iface = _iface_loc("iface.Render", "Render", 2, 2)
    concrete = _loc("impl.Render", "Render", 10, 12)
    occs = [
        _occ(_term("Render", "Iface"), 1, is_def=True),
        _occ(_sym("Render", "Impl#"), 9, is_def=True),
    ]
    symbols = [_sym_info(_sym("Render", "Impl#"), implements=[_term("Render", "Iface")])]
    assert resolve_calls(_index(_FILE, occs, symbols), [iface, concrete]).impl_edges == []


def test_simple_name_strips_rust_analyzer_impl_self_type():
    """#859: rust-analyzer encodes an impl method as `impl#[Type]name().`, so the final descriptor
    component keeps the bracketed self type (`[Planner]plan_match`). The bracket must be stripped so a
    reference's simple name matches the fast pass's callable node name; ~65% of a real Rust index's
    project method references are this shape, and none resolved before the fix."""
    assert _simple_name("rust-analyzer cargo graph 0.1.0 planner/impl#[Planner]plan_match().") == "plan_match"
    # A TRAIT impl carries TWO bracketed owner segments (`[Type][Trait]`); strip every leading group:
    assert _simple_name("rust-analyzer cargo graph 0.1.0 p/impl#[MyStruct][MyTrait]func().") == "func"
    # An owner name with non-identifier chars is backtick-quoted INSIDE its brackets (rust-analyzer's own
    # SCIP fixtures: `impl#[S][`AddAssign<Self>`]add_assign().`); quoting may hide a `]` from the group:
    assert _simple_name("rust-analyzer cargo g 1.0 p/impl#[S][`AddAssign<Self>`]add_assign().") == "add_assign"
    assert _simple_name("rust-analyzer cargo g 1.0 p/impl#[`Buffer<[u8; 4]>`]run().") == "run"
    # An array self type always arrives quoted (brackets are non-identifier chars), never bare-nested:
    assert _simple_name("rust-analyzer cargo g 1.0 p/impl#[`[T; N]`]method().") == "method"
    # Shapes without a leading bracket are unchanged across indexers (no over-stripping):
    assert _simple_name("rust-analyzer cargo graph 0.1.0 Fast#Run#run().") == "run"
    assert _simple_name("scip-typescript npm pkg 1.0 src/`lib.ts`/Fast#run().") == "run"
    assert _simple_name("cxx . pkg v0$ arithmetic/multiply(9b79fb6aee4c0440).") == "multiply"
    # A backtick-quoted special name is untouched (the strip applies only to BARE components):
    assert _simple_name("scip-typescript npm pkg 1.0 src/`m.ts`/C#`#priv`().") == "#priv"
    # A TS computed method name is backtick-quoted and legitimately starts with '[' -- it must survive
    # intact, NOT be stripped to "" (#877 regression: the owner-type strip must not touch quoted names).
    assert _simple_name("scip-typescript npm pkg 1.0 src/`m.ts`/C#`[Symbol.iterator]`().") == "[Symbol.iterator]"


def test_interface_method_term_resolves_to_a_flagged_location():
    # scip-go encodes an interface method as a TERM descriptor (`Iface#Method.`, not `Method().`). A
    # flagged interface-method location accepts that form, so an `iface.Method()` dispatch (a gRPC
    # `stub.Method()` among them) resolves to the interface method node.
    iface_m = CallableLocation("iface_m", "Method", _FILE, 20, 20, "Do",
                               frozenset(), frozenset(), frozenset(), is_interface_method=True)
    caller = _loc("caller", "caller", 1, 10, sites={("Do", 3)})
    term = "scip x pkg v Impl#Do."
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(term, 2),                 # reference at line 3 -- the iface.Do() dispatch
        _occ(term, 19, is_def=True),   # definition at line 20 -- the interface method spec
    ]
    assert _edges([caller, iface_m], occs, require_call_site=True) == {("caller", "iface_m")}


def test_term_descriptor_is_ignored_without_a_flagged_location():
    # A struct FIELD is also a `Type#name.` term. With no flagged interface-method location, a term
    # reference must NOT resolve -- this is what keeps the exclusion's spurious-edge risk contained
    # (and leaves non-Go languages, which flag nothing, entirely unchanged).
    field_loc = _loc("fld", "val", 20, 20)  # not flagged
    caller = _loc("caller", "caller", 1, 10, sites={("val", 3)})
    term = "scip x pkg v Thing#val."
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(term, 2), _occ(term, 19, is_def=True)]
    assert _edges([caller, field_loc], occs, require_call_site=True) == set()


def test_term_without_a_flagged_location_is_a_complete_no_op():
    # Copilot #896: an unflagged term reference must not merely skip the EDGE -- it must not touch
    # seen_by_caller (which drives which fast edges the overlay DROPS) or the metrics either. A TS
    # interface-method term (no language but Go flags) would otherwise be recorded as an external call
    # and silently drop the caller's fast edge with no deep replacement.
    field_loc = _loc("fld", "val", 20, 20)  # not flagged -> no deep location for the term
    caller = _loc("caller", "caller", 1, 10, sites={("val", 3)})
    term = "scip x pkg v Thing#val."
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(term, 2), _occ(term, 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [caller, field_loc], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()  # the fast edge is KEPT, not dropped
    assert deep.metrics["external"] == 0 and deep.metrics["ambiguous"] == 0


# -- function values (`const f = () => {}`): a free TERM descriptor, accepted only for flagged locations ----

def _val(name: str, pkg_path: str = "") -> str:
    # a free TERM descriptor -- `<name>.` with no `#` owner. scip-typescript names a function bound to a
    # variable this way (`src/`m.ts`/f.`), and a plain `const x = 42` the same way.
    return f"scip x pkg v {pkg_path}{name}."


def _fn_value_loc(node_id: str, name: str, line_start: int, line_end: int, *, name_line: int = 0,
                  sites: set[tuple[str, int]] = frozenset(),
                  cols: set[tuple[int, int, str]] = frozenset()) -> CallableLocation:
    # a location flagged `is_function_value` -- the only shape a free term maps to
    return replace(_loc(node_id, name, line_start, line_end, sites, cols),
                   is_function_value=True, name_line=name_line)


def _caller_of(name: str, line: int, col: int = 4) -> CallableLocation:
    # a caller spanning lines 1-10 that calls `name` at (line, col), recorded column-precise as TypeScript does
    return _loc("caller", "caller", 1, 10, sites={(name, line)}, cols={(line, col, name)})


def test_a_free_term_without_a_flagged_location_is_a_complete_no_op():
    # `const f = () => {}` before function values were flagged, and a plain `const x = 42` after: an
    # unflagged location never accepts a term, so the reference leaves no edge, nothing in seen_by_caller
    # (which would drop the caller's fast edge) and no metric.
    target = _loc("f", "f", 20, 21)  # not flagged
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(_val("f"), 2, col=4), _occ(_val("f"), 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), target], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()
    assert deep.metrics["external"] == 0 and deep.metrics["ambiguous"] == 0


def test_an_unmatched_free_term_is_not_exported_as_ambiguous():
    # Go is indexed one module at a time, and `pending_names` exports what this index defines but couldn't
    # pin as `ambiguous`, which vetoes another index's same symbol. A term no flagged location holds (a Go
    # package variable) must stay out of it, so the export is unchanged by function values.
    caller = _caller_of("f", 3)
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(_val("f"), 2, col=4), _occ(_val("f"), 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [caller], require_call_site=True, pending_names=frozenset({"f"}))
    assert deep.ambiguous == set()
    assert deep.pending == []


def test_a_hash_in_a_backticked_file_name_is_no_type_owner():
    # scip-typescript quotes a file name in backticks (`src/`a#b.ts`/f.`): its `#` is part of the name, not a
    # type owner, so `const f = () => {}` in `a#b.ts` is still a free term and its call still resolves.
    target = _fn_value_loc("f", "f", 20, 21)
    term = _val("f", "src/`a#b.ts`/")
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(term, 2, col=4), _occ(term, 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), target], require_call_site=True)
    assert {(e.from_key["id"], e.to_key["id"]) for e in deep.edges} == {("caller", "f")}


def test_a_backtick_quoted_function_value_name_resolves():
    # SCIP quotes a name that is no plain identifier (`const café = () => 1` -> `src/`m.ts`/`café`.`): the term's
    # trailing `.` comes off before the name is unwrapped, so it still matches the fast pass's `café`.
    target = _fn_value_loc("café", "café", 20, 21)
    term = _val("`café`", "src/`m.ts`/")
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(term, 2, col=4), _occ(term, 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("café", 3), target], require_call_site=True)
    assert {(e.from_key["id"], e.to_key["id"]) for e in deep.edges} == {("caller", "café")}
    assert deep.seen_by_caller["caller"] == {"café"}


def test_a_local_symbol_is_never_a_call_target():
    # scip-typescript names a function-scoped `const f = () => {}` `local N`; the fast pass has no node for
    # it. Even a flagged location of that name on that line must not take it.
    target = _fn_value_loc("f", "f", 20, 21)
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ("local 7", 2, col=4), _occ("local 7", 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), target], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()


def test_a_flagged_function_value_resolves_a_call():
    # `const f = () => {}` on line 20, called as `f()` on line 3: the flagged location accepts the term, so the
    # call gets a resolved deep edge and the fast name `f` is marked seen (the overlay replaces its edge).
    target = _fn_value_loc("f", "f", 20, 21)
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(_val("f"), 2, col=4), _occ(_val("f"), 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), target], require_call_site=True)
    assert {(e.from_key["id"], e.to_key["id"]) for e in deep.edges} == {("caller", "f")}
    assert deep.seen_by_caller["caller"] == {"f"}
    assert "f" in deep.covered_ids


def test_a_flagged_function_value_resolves_to_the_same_named_twin_scip_names():
    # The reported case: two `useThing` arrow consts in two folders make the fast pass's name lookup
    # ambiguous, so it drops the call. SCIP names the imported one, so the deep edge goes there alone.
    hooks = _fn_value_loc("hooks.useThing", "useThing", 20, 21)
    legacy = _fn_value_loc("legacy.useThing", "useThing", 30, 31)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_val("useThing", "hooks/"), 2, col=4),
        _occ(_val("useThing", "hooks/"), 19, is_def=True),
        _occ(_val("useThing", "legacy/"), 29, is_def=True),
    ]
    locs = [_caller_of("useThing", 3), hooks, legacy]
    assert _edges(locs, occs, require_call_site=True) == {("caller", "hooks.useThing")}


def test_a_flagged_function_value_passed_as_an_argument_is_not_a_call():
    # `onClick={handler}` / `useEffect(handler)` / `return handler`: SCIP reports a reference, but the fast
    # parse recorded no call at that position. No edge -- and the name must NOT be seen, or the overlay would
    # delete a correct fast edge of that name with no replacement.
    target = _fn_value_loc("handler", "handler", 20, 21)
    caller = _loc("caller", "caller", 1, 10, sites={("useEffect", 3)}, cols={(3, 4, "useEffect")})
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_val("handler"), 2, col=14),  # line 3: `useEffect(handler)` -- the argument, not the call
        _occ(_val("handler"), 19, is_def=True),
    ]
    deep = resolve_calls(_index(_FILE, occs), [caller, target], require_call_site=True)
    assert deep.edges == []
    assert "handler" not in deep.seen_by_caller.get("caller", set())


def test_free_and_interface_terms_never_map_to_each_others_locations():
    # A function value and a Go interface method are both terms. A flagged interface method takes only
    # an owned term (`Iface#Do.`), and a flagged value callable only a top-level one (`Do.`) -- never crossed.
    iface = _iface_loc("iface.Do", "Do", 20, 20)
    value = _fn_value_loc("value.val", "val", 30, 30)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_val("Do"), 2, col=4),                # a free term named like the interface method
        _occ(_val("Do"), 19, is_def=True),
        _occ(_term("val", "Thing"), 3, col=4),     # an owned term named like the value callable
        _occ(_term("val", "Thing"), 29, is_def=True),
    ]
    caller = _loc("caller", "caller", 1, 10, sites={("Do", 3), ("val", 4)}, cols={(3, 4, "Do"), (4, 4, "val")})
    deep = resolve_calls(_index(_FILE, occs), [caller, iface, value], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()


def test_a_definition_on_the_declared_name_line_matches_a_split_declaration():
    # `export const f =\n  async () => {...}` (Prettier splits a long one): SCIP anchors the definition at the
    # name on line 20, while the fast pass spans the arrow from line 21. `name_line` lets the two meet.
    split = _fn_value_loc("f", "f", 21, 25, name_line=20)
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(_val("f"), 2, col=4), _occ(_val("f"), 19, is_def=True)]
    assert _edges([_caller_of("f", 3), split], occs, require_call_site=True) == {("caller", "f")}
    # Without the name line, the definition falls outside the span: no edge, and still a complete no-op.
    unsplit = _fn_value_loc("f", "f", 21, 25)
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), unsplit], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()


def test_two_flagged_function_values_on_one_line_stay_ambiguous():
    # Two same-named locations on the definition's line can't be told apart: the call counts as ambiguous,
    # emits nothing, and keeps the fast edge (not seen).
    first = _fn_value_loc("first.f", "f", 20, 20)
    second = _fn_value_loc("second.f", "f", 20, 20)
    occs = [_occ(_sym("caller"), 0, is_def=True), _occ(_val("f"), 2, col=4), _occ(_val("f"), 19, is_def=True)]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), first, second], require_call_site=True)
    assert deep.edges == []
    assert deep.metrics["ambiguous"] == 1
    assert deep.seen_by_caller.get("caller", set()) == set()


def test_two_free_terms_on_one_line_do_not_share_one_flagged_location():
    # `namespace A { export const f = () => 1; } namespace B { export const f = Math.random; }` on one line: only
    # A.f is a function, but B.f's term matches A.f's location by name and line too (TypeScript gives no column
    # range). Bound to it, a call to B.f() would get a false edge to A.f. Two symbols for one location are
    # ambiguous: no edge, and the fast edge is kept (not seen). (CodeRabbit, #1143)
    a_f = _fn_value_loc("A.f", "f", 20, 20)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_val("f", "A/"), 19, is_def=True, col=30),
        _occ(_val("f", "B/"), 19, is_def=True, col=70),
        _occ(_val("f", "B/"), 2, col=4),       # line 3: `B.f()`
    ]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("f", 3), a_f], require_call_site=True)
    assert deep.edges == []
    assert deep.seen_by_caller.get("caller", set()) == set()


def test_a_function_value_calling_itself_is_kept_under_emit_self_calls():
    # Recursion inside an arrow (`const walk = (n) => n && walk(n - 1)`): TypeScript passes emit_self_calls,
    # so the self-edge is resolved like a function declaration's.
    walk = _fn_value_loc("walk", "walk", 20, 25, sites={("walk", 22)}, cols={(22, 8, "walk")})
    occs = [_occ(_val("walk"), 19, is_def=True), _occ(_val("walk"), 21, col=8)]
    assert _edges([walk], occs, require_call_site=True, emit_self_calls=True) == {("walk", "walk")}


def test_a_function_value_is_a_covered_caller_so_a_wrong_fast_guess_is_retired():
    # The caller side: an arrow component (`const Comp = () => { format(d) }`) is now a callable the deep pass
    # covers. SCIP identifies `format` as a library call, so the fast pass's guess of a same-named project
    # `format` is retired by the overlay -- before, an arrow caller was never covered and the guess stayed.
    comp = _fn_value_loc("Comp", "Comp", 1, 10, sites={("format", 3)}, cols={(3, 4, "format")})
    local_format = _loc("utils.format", "format", 30, 31)
    occs = [
        _occ(_val("Comp"), 0, is_def=True),
        _occ(_sym("format", "npm/date-fns/"), 2, col=4),  # defined in no document here: a library call
        _occ(_sym("format", "utils/"), 29, is_def=True),
    ]
    locs = [comp, local_format]
    deep = resolve_calls(_index(_FILE, occs), locs, require_call_site=True)
    assert "Comp" in deep.covered_ids
    assert deep.metrics["external"] == 1
    wrong_guess = GraphEdge("CALLS", "Function", {"id": "Comp"}, "Function", {"id": "utils.format"},
                            {"resolution": "name"})
    assert should_drop_name_edge(wrong_guess, deep, {loc.id: loc for loc in locs})


def test_a_call_from_a_function_value_to_a_wrapped_component_keeps_its_fast_edge():
    # `const Button = forwardRef(...)` has no Function node (a wrapped value), so its term is unflagged and a
    # complete no-op. A call to it from a now-covered arrow caller must keep the fast edge it has.
    comp = _fn_value_loc("Comp", "Comp", 1, 10, sites={("Button", 3)}, cols={(3, 4, "Button")})
    button = _loc("Button", "Button", 30, 31)  # stands in for whatever the fast pass linked; not flagged
    occs = [
        _occ(_val("Comp"), 0, is_def=True),
        _occ(_val("Button"), 2, col=4),
        _occ(_val("Button"), 29, is_def=True),
    ]
    locs = [comp, button]
    deep = resolve_calls(_index(_FILE, occs), locs, require_call_site=True)
    fast_edge = GraphEdge("CALLS", "Function", {"id": "Comp"}, "Function", {"id": "Button"},
                          {"resolution": "name"})
    assert not should_drop_name_edge(fast_edge, deep, {loc.id: loc for loc in locs})


def test_a_call_through_a_property_with_a_setter_does_not_reach_the_setter():
    # `class Ctx { get send() {...} set send(v) {...} }` and `c.send('hi')`: scip-typescript references both
    # `<get>send` and `<set>send` at the call's position. A call reads the property, never assigns it, so only
    # the getter is a target. (Code review, #1143)
    getter = CallableLocation("Ctx.send.get", "Method", _FILE, 20, 22, "send", frozenset())
    setter = CallableLocation("Ctx.send.set", "Method", _FILE, 25, 27, "send", frozenset())
    get_sym, set_sym = _sym("`<get>send`", "Ctx#"), _sym("`<set>send`", "Ctx#")
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(get_sym, 2, col=4), _occ(set_sym, 2, col=4),   # line 3: `c.send('hi')`
        _occ(get_sym, 19, is_def=True), _occ(set_sym, 24, is_def=True),
    ]
    deep = resolve_calls(_index(_FILE, occs), [_caller_of("send", 3), getter, setter], require_call_site=True)
    assert {e.to_key["id"] for e in deep.edges} == {"Ctx.send.get"}
    assert deep.metrics["external"] == 0  # the setter reference is no call at all, not an external one


def test_a_setter_reference_does_not_retire_the_fast_edge_of_an_ambiguous_getter_call():
    # `class Ctx { get x() {...} set x(v) {...} }` on one line: TypeScript gives no column range, so the getter's
    # definition matches both same-named, same-line locations and is ambiguous -- its call keeps the fast edge.
    # The `<set>x` reference at the same call position must not then count as an identified (external) call:
    # that would mark `x` seen and the overlay would retire the fast edge with nothing in its place.
    # (Code review, #1143)
    getter = CallableLocation("Ctx.x.get", "Method", _FILE, 20, 20, "x", frozenset())
    setter = CallableLocation("Ctx.x.set", "Method", _FILE, 20, 20, "x", frozenset())
    get_sym, set_sym = _sym("`<get>x`", "Ctx#"), _sym("`<set>x`", "Ctx#")
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(get_sym, 2, col=4), _occ(set_sym, 2, col=4),   # line 3: `c.x(1)`
        _occ(get_sym, 19, is_def=True, col=14), _occ(set_sym, 19, is_def=True, col=40),
    ]
    locs = [_caller_of("x", 3), getter, setter]
    deep = resolve_calls(_index(_FILE, occs), locs, require_call_site=True)
    assert deep.edges == []
    assert deep.metrics["external"] == 0
    fast = GraphEdge("CALLS", "Function", {"id": "caller"}, "Method", {"id": "Ctx.x.get"}, {"resolution": "name"})
    assert not should_drop_name_edge(fast, deep, {loc.id: loc for loc in locs})


def test_a_call_through_a_getter_resolves_to_the_getters_node():
    # scip-typescript names an accessor `<get>name` / `<set>name` (`Context#`<get>newResponse`().`), the fast pass
    # names it `name`. Unmatched, the definition maps to no location, a call `c.newResponse(...)` is counted as
    # external, and the overlay retires the caller's fast edge to the getter with nothing in its place.
    getter = CallableLocation("Context.newResponse", "Method", _FILE, 20, 22, "newResponse", frozenset())
    caller = _caller_of("newResponse", 3)
    sym = _sym("`<get>newResponse`", "Context#")
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(sym, 2, col=4),                 # line 3: `c.newResponse(body)` -- a call through the getter
        _occ(sym, 5, col=4),                 # line 6: `const r = c.newResponse` -- a read, not a call
        _occ(sym, 19, is_def=True),
    ]
    deep = resolve_calls(_index(_FILE, occs), [caller, getter], require_call_site=True)
    assert [(e.from_key["id"], e.to_key["id"], e.properties["lines"]) for e in deep.edges] == [
        ("caller", "Context.newResponse", [3])]
    assert deep.metrics["external"] == 0


def test_a_deep_calls_edge_carries_its_reference_lines():
    # #950: a resolved deep edge keeps call-site evidence like the fast passes -- the 1-based line of every
    # gated reference to its target, sorted and de-duplicated; a filtered value reference adds none.
    caller = _loc("caller", "caller", 1, 12, {("target", 3), ("target", 7)})
    target = _loc("target", "target", 20, 21)
    occs = [
        _occ(_sym("caller"), 0, is_def=True),
        _occ(_sym("target"), 6),            # line 7
        _occ(_sym("target"), 2),            # line 3
        _occ(_sym("target"), 2, col=9),     # line 3 again (a second call on the line)
        _occ(_sym("target"), 9),            # line 10 -- a value reference, gated out
        _occ(_sym("target"), 19, is_def=True),
    ]
    edges = resolve_calls(_index(_FILE, occs), [caller, target], require_call_site=True).edges
    assert [(e.from_key["id"], e.to_key["id"], e.properties["lines"]) for e in edges] == [("caller", "target", [3, 7])]


def test_a_deep_edge_from_a_caller_defined_in_two_files_carries_no_lines():
    # One caller id in two files (two `fn main`): the fast passes give its edges `lines: None`, and the deep
    # edge must agree rather than cite one file's line on the shared node.
    caller_a = _loc("main", "main", 1, 5, {("target", 3)})
    caller_b = replace(caller_a, rel_path="src/other.ts")
    target = _loc("target", "target", 20, 21)
    occs = [_occ(_sym("main"), 0, is_def=True), _occ(_sym("target"), 2), _occ(_sym("target"), 19, is_def=True)]
    edges = resolve_calls(_index(_FILE, occs), [caller_a, caller_b, target], require_call_site=True).edges
    assert [(e.from_key["id"], e.to_key["id"], e.properties["lines"]) for e in edges] == [("main", "target", None)]


def test_a_deep_edge_from_a_caller_flagged_multi_file_carries_no_lines():
    # A producer that keeps ONE location per id (C++ free functions, a repeated Java type) flags an id with
    # bodies in several files: the deep edge must give `lines: None` like the fast pass, not keep one file's.
    caller = replace(_loc("run", "run", 1, 5, {("target", 3)}), multi_file=True)
    target = _loc("target", "target", 20, 21)
    occs = [_occ(_sym("run"), 0, is_def=True), _occ(_sym("target"), 2), _occ(_sym("target"), 19, is_def=True)]
    edges = resolve_calls(_index(_FILE, occs), [caller, target], require_call_site=True).edges
    assert [(e.from_key["id"], e.to_key["id"], e.properties["lines"]) for e in edges] == [("run", "target", None)]
