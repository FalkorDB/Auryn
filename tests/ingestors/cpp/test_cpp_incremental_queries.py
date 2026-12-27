"""C++ incremental queries bound a project by its File id range, never a symbol-id range (no FalkorDB)."""

from __future__ import annotations

from auryn.ingestors.cpp import incremental
from auryn.ingestors.cpp.ids import project_id


def test_file_range_excludes_dotted_and_prefixed_siblings():
    lo, hi = incremental._file_range(project_id("app"))
    assert lo <= "cpp://app/file/a.cc" < hi
    assert lo <= "cpp://app/file/sub/b.hpp" < hi
    assert lo <= "cpp://app/file/\U0001f600.hpp" < hi  # past chr(0xFFFF)
    for other in (
        "cpp://app.copy/file/a.cc",
        "cpp://app.class/file/a.cc",
        "cpp://app2/file/a.cc",
        "cpp://app/namespace/ns",
        "cpp://app.class.foo",
    ):
        assert not (lo <= other < hi), f"{other} must not fall inside {lo}..{hi}"
