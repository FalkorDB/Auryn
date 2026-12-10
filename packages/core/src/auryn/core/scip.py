"""A tiny, dependency-free reader for the subset of SCIP (Sourcegraph Code Intelligence Protocol,
https://github.com/sourcegraph/scip) that the deep passes need: per document, every occurrence's
symbol, its start line, and whether that occurrence is the symbol's definition.

SCIP indexers (`rust-analyzer scip`, `scip-typescript index`, scip-java/scip-go, ...) all emit an
`index.scip` protobuf (there is no JSON form) in the SAME wire format, and the repo deliberately carries
no protobuf runtime (lean-install ethos -- see why pyright was dropped). SCIP's wire schema for the
handful of fields we read is small and stable, so we decode the varint / length-delimited wire format by
hand rather than taking a `protobuf` dependency. Field numbers are from scip.proto:

    Index.documents            = 2   (repeated Document)
    Document.relative_path     = 1   (string)
    Document.occurrences       = 2   (repeated Occurrence)
    Occurrence.range             = 1   (DEPRECATED repeated int32 -- [line, startCol, endCol] or
                                         [startLine, startCol, endLine, endCol]; 0-based)
    Occurrence.symbol            = 2   (string)
    Occurrence.symbol_roles      = 3   (int32 bitmask; Definition = 0x1)
    Occurrence.single_line_range = 8   (SingleLineRange{line=1, start_character=2, end_character=3})
    Occurrence.multi_line_range  = 9   (MultiLineRange{start_line=1, start_character=2, end_line=3, ...})

Newer indexers (scip-go, and the scip-code/scip schema generally) emit the TYPED `single_line_range`(8) /
`multi_line_range`(9) instead of the deprecated packed `range`(1); rust-analyzer / scip-typescript still
emit `range`(1). We read whichever is present (typed takes precedence, per the proto) -- only the start
line is needed for the containment join. The deep passes derive CALLS from occurrence containment, not
from the symbol table; the only symbol-table data we read is `Document.symbols` ->
`SymbolInformation.relationships` with `is_implementation` set, exposed as `Document.implementations`
for the interface-dispatch bridge (see core.scip_resolve). Diagnostics / external_symbols are ignored."""

from __future__ import annotations

from dataclasses import dataclass

_WIRE_VARINT = 0
_WIRE_LEN = 2
_WIRE_I64 = 1
_WIRE_I32 = 5

SYMBOL_ROLE_DEFINITION = 0x1


@dataclass(frozen=True)
class Occurrence:
    symbol: str
    start_line: int  # 0-based (the SCIP range's first element)
    is_definition: bool
    start_char: int = 0  # 0-based start column (2nd range element), in the index's position encoding --
    # indexer-specific (scip-typescript emits UTF-16 code units, rust-analyzer UTF-8), so only a consumer
    # that knows its indexer's encoding (and recorded call-site columns in the SAME one) may join on it.


@dataclass(frozen=True)
class Document:
    relative_path: str
    occurrences: tuple[Occurrence, ...]
    language: str = ""  # Document.language(4): the indexer's language name ("TypeScript", "go", "CPP", ...),
    # casing varies by indexer; "" when the index omits it. Used by the generic importer to tag File nodes.
    implementations: tuple[tuple[str, str], ...] = ()  # (implementer_symbol, implemented_symbol) pairs from
    # Document.symbols(3) SymbolInformation.relationships(4) where is_implementation(3) is set -- e.g. a
    # concrete method `T#M().` is_implementation of an interface method `I#M.`. Lets the deep pass bridge an
    # interface-dispatched call (which resolves only to the interface method spec, a dead-end for
    # reachability) across to the concrete implementations that actually carry the body (see scip_resolve).


def _read_varint(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7


def _fields(data: bytes):
    """Yield (field_number, wire_type, payload) over one protobuf message. For LEN fields the payload
    is the raw bytes slice; for VARINT it's the int; fixed-width fields are returned as raw bytes."""
    i, n = 0, len(data)
    while i < n:
        tag, i = _read_varint(data, i)
        field_num, wire = tag >> 3, tag & 0x7
        if wire == _WIRE_VARINT:
            value, i = _read_varint(data, i)
            yield field_num, wire, value
        elif wire == _WIRE_LEN:
            length, i = _read_varint(data, i)
            yield field_num, wire, data[i : i + length]
            i += length
        elif wire == _WIRE_I64:
            yield field_num, wire, data[i : i + 8]
            i += 8
        elif wire == _WIRE_I32:
            yield field_num, wire, data[i : i + 4]
            i += 4
        else:  # SGROUP/EGROUP (3/4) never appear in SCIP
            raise ValueError(f"unsupported protobuf wire type {wire}")


def _packed_varints(data: bytes) -> list[int]:
    out, i, n = [], 0, len(data)
    while i < n:
        value, i = _read_varint(data, i)
        out.append(value)
    return out


def _sub_range_line_char(data: bytes) -> tuple[int, int]:
    """The (start line, start_character) of a SingleLineRange{line=1, start_character=2} / MultiLineRange
    {start_line=1, start_character=2, ...}. Both are proto3 scalars, so a producer OMITS one when it is 0
    (line/col 0 = a file's first line/column); the sub-message's mere presence establishes a typed range,
    so an absent field means 0, not 'missing'."""
    line = char = 0
    for field_num, wire, value in _fields(data):
        if wire == _WIRE_VARINT:
            if field_num == 1:
                line = value
            elif field_num == 2:
                char = value
    return line, char


def _parse_occurrence(data: bytes) -> Occurrence | None:
    symbol = ""
    packed: list[int] = []  # deprecated range(1): [startLine, startCol, endCol(, endLine, endCol)]
    typed_line = -1         # single_line_range(8) / multi_line_range(9), once a typed range is seen
    typed_char = 0
    has_typed = False       # whether a typed-range field was present (it takes precedence per the proto)
    roles = 0
    for field_num, wire, value in _fields(data):
        if field_num == 1:  # deprecated range -- packed (proto3 default) or, legacy, repeated varints
            if wire == _WIRE_LEN:
                packed.extend(_packed_varints(value))  # EXTEND: a packed field may be split across segments
            elif wire == _WIRE_VARINT:  # non-packed: appended in declared order (line, startCol, ...)
                packed.append(value)
        elif field_num in (8, 9) and wire == _WIRE_LEN:  # single_line_range / multi_line_range
            has_typed = True
            typed_line, typed_char = _sub_range_line_char(value)
        elif field_num == 2 and wire == _WIRE_LEN:  # symbol
            symbol = value.decode("utf-8", "replace")
        elif field_num == 3 and wire == _WIRE_VARINT:  # symbol_roles
            roles = value
    if has_typed:  # a present typed range wins, even at line/col 0
        start_line, start_char = typed_line, typed_char
    else:
        start_line = packed[0] if packed else -1
        start_char = packed[1] if len(packed) >= 2 else 0  # 2nd element = startCol in both packed forms
    if not symbol or start_line < 0:
        return None
    return Occurrence(symbol=symbol, start_line=start_line, start_char=start_char,
                      is_definition=bool(roles & SYMBOL_ROLE_DEFINITION))


def _parse_symbol_information(data: bytes) -> tuple[str, tuple[str, ...]]:
    """Decode a SymbolInformation{symbol=1, relationships=4} into (symbol, implemented_symbols) -- the
    symbols it IS AN IMPLEMENTATION OF. Each Relationship{symbol=1, is_implementation=3(bool)} names a
    related symbol; we keep only those flagged is_implementation. scip-go sets this on a concrete method
    for each interface method it satisfies (`T#M().` -> `I#M.`); emitting nothing for types without an
    implements relationship keeps the pairs method-level, which is what reachability needs."""
    symbol = ""
    implemented: list[str] = []
    for field_num, wire, value in _fields(data):
        if field_num == 1 and wire == _WIRE_LEN:  # symbol
            symbol = value.decode("utf-8", "replace")
        elif field_num == 4 and wire == _WIRE_LEN:  # relationships (repeated Relationship)
            rel_symbol = ""
            is_impl = False
            for rf, rw, rv in _fields(value):
                if rf == 1 and rw == _WIRE_LEN:  # Relationship.symbol
                    rel_symbol = rv.decode("utf-8", "replace")
                elif rf == 3 and rw == _WIRE_VARINT:  # Relationship.is_implementation
                    is_impl = bool(rv)
            if is_impl and rel_symbol:
                implemented.append(rel_symbol)
    return symbol, tuple(implemented)


def _parse_document(data: bytes) -> Document:
    relative_path = ""
    language = ""
    occurrences: list[Occurrence] = []
    implementations: list[tuple[str, str]] = []
    for field_num, wire, value in _fields(data):
        if field_num == 1 and wire == _WIRE_LEN:  # relative_path
            relative_path = value.decode("utf-8", "replace")
        elif field_num == 2 and wire == _WIRE_LEN:  # occurrences
            occ = _parse_occurrence(value)
            if occ is not None:
                occurrences.append(occ)
        elif field_num == 3 and wire == _WIRE_LEN:  # symbols (repeated SymbolInformation)
            sym, implemented = _parse_symbol_information(value)
            if sym:
                implementations.extend((sym, impl) for impl in implemented)
        elif field_num == 4 and wire == _WIRE_LEN:  # language
            language = value.decode("utf-8", "replace")
    return Document(relative_path=relative_path, occurrences=tuple(occurrences), language=language,
                    implementations=tuple(implementations))


def parse_index(data: bytes) -> list[Document]:
    """Decode an `index.scip` byte string into its documents (relative_path + occurrences)."""
    documents: list[Document] = []
    for field_num, wire, value in _fields(data):
        if field_num == 2 and wire == _WIRE_LEN:  # Index.documents
            documents.append(_parse_document(value))
    return documents
