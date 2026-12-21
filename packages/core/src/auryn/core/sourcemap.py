"""Source maps (version 3), read just far enough to move a position in generated code back to the
source it came from: what istanbul-lib-source-maps does before it reports coverage.

Coverage that a tool records on transformed code (Jest instruments the output of a transformer that
can't instrument, such as SWC, and attaches the transform's map as `inputSourceMap`) has the
generated code's lines; this maps them back to the file's own.
"""

from __future__ import annotations

import bisect
import posixpath

_B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def _vlq(segment: str) -> list[int]:
    """A Base64 VLQ segment -> its numbers."""
    out, value, shift = [], 0, 0
    for ch in segment:
        digit = _B64[ch]
        value += (digit & 31) << shift
        if digit & 32:
            shift += 5
            continue
        out.append(-(value >> 1) if value & 1 else value >> 1)
        value, shift = 0, 0
    if shift:
        raise ValueError(f"unfinished VLQ segment {segment!r}")
    return out


class SourceMap:
    """A decoded map: for each generated line, its segments as (generated column, source index,
    original line, original column), lines and columns from 0, sorted by generated column. A
    segment that names no source position keeps source index -1: it starts a region that maps
    nowhere. A map that doesn't decode raises ValueError."""

    def __init__(self, data: dict):
        root = data.get("sourceRoot") or ""
        # a source without a name (null, as the format allows): "", the generated file itself
        names = [s if isinstance(s, str) else "" for s in (data.get("sources") or [])]
        self.sources = [posixpath.join(root, s) if isinstance(root, str) and root and s and not posixpath.isabs(s)
                        else s for s in names]
        self.lines: list[list[tuple[int, int, int, int]]] = []
        src = oline = ocol = 0
        for text in (data.get("mappings") or "").split(";"):
            gcol, segs = 0, []
            for seg in text.split(","):
                if not seg:
                    continue
                n = _vlq(seg)
                if len(n) not in (1, 4, 5):
                    raise ValueError(f"a segment of {len(n)} fields: {seg!r}")
                gcol += n[0]
                if len(n) == 1:  # no source position: the region from here maps nowhere
                    segs.append((gcol, -1, 0, 0))
                    continue
                src, oline, ocol = src + n[1], oline + n[2], ocol + n[3]
                if not 0 <= src < len(self.sources) or oline < 0 or ocol < 0:
                    raise ValueError(f"a segment out of range: {seg!r}")
                segs.append((gcol, src, oline, ocol))
            segs.sort()
            self.lines.append(segs)

    def original(self, line: int, column: float) -> tuple[int, int, int] | None:
        """Generated (line from 1, column from 0) -> (source index, original line from 1, original
        column from 0): the segment at or before the column on that line, else the line's first
        one after it; None when the line maps nothing or the position is in a region that does."""
        segs = self.lines[line - 1] if 0 < line <= len(self.lines) else []
        if not segs:
            return None
        i = bisect.bisect_right(segs, (column, float("inf"))) - 1
        g = segs[i] if i >= 0 else segs[0]
        return None if g[1] < 0 else (g[1], g[2] + 1, g[3])
