

def test_blank_literal_names_keep_similar_file_names_apart():
    from auryn.ingestors.go.file_parser import parse_source
    src = b"package p\n\nvar _ = func() {}\n"
    names = {f.name for p in ("a-b.go", "a_b.go") for f in parse_source(src, p).functions}
    assert len(names) == 2
