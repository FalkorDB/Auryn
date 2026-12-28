"""The Rust resync's graph reads send no repo-sized `IN $list` in one query (#975): every such list
goes through `ro_rows_chunked`, which the suite shrinks to slices of 3 (tests/conftest.py)."""

from __future__ import annotations

from types import SimpleNamespace

from auryn.core import graph_client
from auryn.ingestors.rust import incremental
from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust.ids import project_id


class _Recorder:
    """A reader that answers nothing and records the size of every list parameter it is sent."""

    def __init__(self):
        self.sizes: list[int] = []

    def ro_query(self, cypher, params=None):
        self.sizes.extend(len(v) for v in (params or {}).values() if isinstance(v, list))
        return SimpleNamespace(result_set=[])


def test_the_same_name_rebind_read_of_existing_ids_is_chunked():
    # An edit defining many types and functions: the "which of these ids exist already" read is
    # as long as the change, so it must be sliced.
    src = "".join(f"pub struct S{i};\npub fn f{i}() {{}}\n" for i in range(10))
    raw = parse_source(src.encode(), "src/many.rs")
    rec = _Recorder()
    incremental._same_name_rebind_files(rec, project_id("demo"), [raw])
    assert rec.sizes and max(rec.sizes) <= graph_client._LIST_CHUNK
