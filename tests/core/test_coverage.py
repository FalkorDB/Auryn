from auryn.core.coverage import FileCoverage, attribute, parse_lcov

LCOV = """TN:t1
SF:/repo/src/a.rs
DA:1,3
DA:2,0
DA:5,1
end_of_record
TN:t2
SF:/repo/src/a.rs
DA:2,4
end_of_record
SF:/repo/src/b.rs
DA:1,0
end_of_record
"""


def test_parse_lcov_sums_hits_per_file_and_keeps_tests():
    recs = {r.path: r for r in parse_lcov(LCOV)}
    assert recs["/repo/src/a.rs"].lines == {1: 3, 2: 4, 5: 1}
    assert recs["/repo/src/a.rs"].tests == {"t1", "t2"}
    assert recs["/repo/src/b.rs"].tests == set()


def test_attribute_by_span_and_root_strip():
    syms = [
        {"id": "f", "name": "f", "path": "src/a.rs", "line_start": 1, "line_end": 3},
        {"id": "g", "name": "g", "path": "src/a.rs", "line_start": 4, "line_end": 9},
        {"id": "h", "name": "h", "path": "src/b.rs", "line_start": 1, "line_end": 1},
        {"id": "x", "name": "x", "path": "src/other.rs", "line_start": 1, "line_end": 5},
        {"id": "e", "name": "e", "path": "src/a.rs", "line_start": 20, "line_end": 30},
    ]
    out = attribute(parse_lcov(LCOV), syms, root="/repo")
    assert out["f"].verdict == "covered" and (out["f"].covered, out["f"].total) == (2, 2)
    assert out["g"].verdict == "covered"
    assert out["h"].verdict == "not_covered"
    assert "x" not in out  # file not in the report -> unknown
    assert "e" not in out  # no executable line in span -> unknown


def test_partial():
    recs = [FileCoverage("a.py", {1: 1, 2: 0})]
    out = attribute(recs, [{"id": "f", "name": "f", "path": "a.py", "line_start": 1, "line_end": 2}])
    assert out["f"].verdict == "partial"


def test_covered_lines_counts_only_executed_lines_in_span():
    from auryn.core.coverage import covered_lines

    recs = [FileCoverage("a.py", {1: 1, 2: 0, 3: 5, 9: 1})]
    syms = [
        {"id": "f", "name": "f", "path": "a.py", "line_start": 1, "line_end": 3},
        {"id": "g", "name": "g", "path": "a.py", "line_start": 4, "line_end": 8},
    ]
    assert covered_lines(recs, syms) == {"f": 2}
