"""A pyproject.toml change touching only descriptive metadata (`[project]`'s description, readme,
keywords, classifiers, authors, maintainers, license, urls, and Poetry's equivalents) selects only what
may read that metadata, as a documentation change does; anything else in it still runs every test.
Both sides are parsed as TOML and compared with those keys removed, not diffed by line."""

from __future__ import annotations

import pytest

from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

PEP621 = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "pkg"
version = "1.0.0"
description = "A package"
requires-python = ">=3.10"
dependencies = ["requests>=2"]
classifiers = ["Programming Language :: Python :: 3"]

[project.urls]
Homepage = "https://example.com"

[project.scripts]
pkg = "pkg.cli:main"

[tool.pytest.ini_options]
addopts = "-q"
"""

POETRY = """\
[tool.poetry]
name = "pkg"
version = "1.0.0"
description = "A package"
authors = ["A <a@example.com>"]
homepage = "https://example.com"

[tool.poetry.dependencies]
python = "^3.10"
requests = "^2"
"""


def _edit(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        assert old in text, old
        text = text.replace(old, new, 1)
    return text


META_ONLY = [
    ("description", PEP621, [('description = "A package"', 'description = "A better package"')]),
    ("classifiers and urls", PEP621, [('classifiers = ["Programming Language :: Python :: 3"]',
                                       'classifiers = ["Programming Language :: Python :: 3", "Typing :: Typed"]'),
                                      ('Homepage = "https://example.com"', 'Homepage = "https://example.org"\n'
                                                                           'Issues = "https://example.org/issues"')]),
    ("keywords, authors, license added", PEP621, [('description = "A package"',
                                                   'description = "A package"\nkeywords = ["x"]\n'
                                                   'authors = [{name = "A"}]\nlicense = "MIT"')]),
    ("poetry description and homepage", POETRY, [('description = "A package"', 'description = "Another"'),
                                                 ('homepage = "https://example.com"', 'homepage = "https://x.org"')]),
    ("description, an unchanged nan beside it", PEP621 + "\n[tool.x]\nratio = nan\n",
     [('description = "A package"', 'description = "New"')]),
]

RUN_ALL = [
    ("description and a dependency", PEP621, [('description = "A package"', 'description = "New"'),
                                              ('"requests>=2"', '"requests>=2", "rich"')]),
    ("description and pytest's options", PEP621, [('description = "A package"', 'description = "New"'),
                                                  ('addopts = "-q"', 'addopts = "-q -x"')]),
    ("version", PEP621, [('version = "1.0.0"', 'version = "1.0.1"')]),
    ("requires-python", PEP621, [('">=3.10"', '">=3.11"')]),
    ("an entry point", PEP621, [('pkg = "pkg.cli:main"', 'pkg = "pkg.cli:run"')]),
    ("the build system", PEP621, [('"hatchling"]', '"hatchling>=1.20"]')]),
    ("the name", PEP621, [('name = "pkg"', 'name = "pkg2"')]),
    ("dynamic", PEP621, [('version = "1.0.0"', 'dynamic = ["version"]')]),
    ("poetry description and a dependency", POETRY, [('description = "A package"', 'description = "New"'),
                                                     ('requests = "^2"', 'requests = "^3"')]),
    ("poetry version", POETRY, [('version = "1.0.0"', 'version = "2.0.0"')]),
    # a setting's type changed, which Python's == would miss (True == 1 == 1.0)
    ("a bool turned int", PEP621 + "\n[tool.x]\nflag = true\n", [("flag = true", "flag = 1")]),
    ("an int turned float", PEP621 + "\n[tool.x]\nlimit = 1\n", [("limit = 1", "limit = 1.0")]),
    # a [tool.poetry] table of metadata alone, added: a tool may tell Poetry's projects by the table
    ("a poetry table added", PEP621, [("[tool.pytest.ini_options]", '[tool.poetry]\ndescription = "x"\n\n[tool.pytest.ini_options]')]),
]


@pytest.mark.parametrize("why, base, pairs", META_ONLY, ids=[c[0] for c in META_ONLY])
def test_a_metadata_only_edit_changes_nothing(why, base, pairs):
    assert test_impact.pyproject_metadata_only(base, _edit(base, *pairs))


@pytest.mark.parametrize("why, base, pairs", RUN_ALL, ids=[c[0] for c in RUN_ALL])
def test_any_other_edit_is_not_metadata_only(why, base, pairs):
    assert not test_impact.pyproject_metadata_only(base, _edit(base, *pairs))


def test_dist_names_and_metadata_readers():
    assert test_impact.pyproject_dist_names(PEP621) == {"pkg"}
    assert test_impact.pyproject_dist_names('[project]\nname = "My.Pkg_x"\n') == {"my-pkg-x"}
    assert test_impact.pyproject_dist_names("not toml [") == set()
    reads = test_impact._reads_dist_metadata
    assert reads("import importlib.metadata as im\nim.version('my-pkg-x')", {"my-pkg-x"})
    assert reads("import pkg_resources\npkg_resources.get_distribution('My_Pkg_X')", {"my-pkg-x"})
    assert reads("from importlib import metadata as im\nim.metadata('my.pkg.x')['Summary']", {"my-pkg-x"})
    assert reads("from importlib import abc, metadata\nmetadata.metadata('my__pkg-x')", {"my-pkg-x"})
    assert reads("from importlib import (\n    abc,\n    metadata as md,\n)\nmd.metadata('my-pkg-x')", {"my-pkg-x"})
    assert not reads("from importlib import (\n    abc,\n)\nmetadata = 1\nprint('my-pkg-x')", {"my-pkg-x"})
    assert not reads("from importlib.metadata import version\nversion('my-pkg-xy')", {"my-pkg-x"})
    assert not reads("from importlib.metadata import version\nversion('other')", {"my-pkg-x"})
    assert not reads("print('my-pkg-x')", {"my-pkg-x"})


def test_a_table_nested_deeper_than_recursion_compares():
    deep = "[tool." + ".".join(f"t{i}" for i in range(990)) + "]\nx = 1\n"  # (tomllib's own cap: 1,000 parts)
    assert test_impact.pyproject_metadata_only(PEP621 + deep, _edit(PEP621, *META_ONLY[0][2]) + deep)
    assert not test_impact.pyproject_metadata_only(PEP621 + deep, PEP621 + deep.replace("x = 1", "x = 2"))


def test_an_unparsable_or_missing_side_is_not_metadata_only():
    broken = PEP621.replace('description = "A package"', 'description = "unterminated')
    assert not test_impact.pyproject_metadata_only(PEP621, broken)
    assert not test_impact.pyproject_metadata_only(broken, PEP621)
    assert not test_impact.pyproject_metadata_only(None, PEP621)  # added (or moved here)
    assert not test_impact.pyproject_metadata_only(PEP621, None)  # deleted


def test_a_document_tomllib_refuses_as_too_deep_is_unparsable(monkeypatch):
    import tomllib

    def refuse(text):
        raise RecursionError("TOML key has more than the allowed 1000 parts")  # (Python 3.12.9+, 3.13.2+)

    monkeypatch.setattr(tomllib, "loads", refuse)
    assert not test_impact.pyproject_metadata_only(PEP621, PEP621)


@pytest.mark.parametrize("path", ["pyproject.toml", "pkg/pyproject.toml"])
def test_selection_for_metadata_is_its_readers_and_everything_otherwise(graph, tmp_path, path):
    """End to end through select_tests, at the root and in a package's folder: a metadata-only edit
    selects only what may read the metadata (from the file, or installed); with a dependency too, or TOML that doesn't parse, the file selects as before
    (every test, here)."""
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def area(w, h):\n    return w * h\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import area\n\n\ndef test_area():\n"
                                                "    assert area(2, 2) == 4\n")
    # a helper reading the manifest, and a test using it whose own file doesn't name it
    (root / "pkg" / "meta.py").write_text("import tomllib\n\n\ndef summary():\n"
                                          "    with open('pyproject.toml', 'rb') as fh:\n"
                                          "        return tomllib.load(fh)['project']['description']\n")
    (root / "tests" / "test_helper.py").write_text("from pkg.meta import summary\n\n\ndef test_helper():\n"
                                                   "    assert summary()\n")
    # a test reading the installed metadata, by the distribution's name, and code doing so for another
    (root / "tests" / "test_installed.py").write_text("from importlib.metadata import metadata\n\n\n"
                                                      "def test_installed():\n    assert metadata('pkg')['Summary']\n")
    (root / "pkg" / "about.py").write_text("import importlib.metadata\n\n\ndef about():\n"
                                           "    return importlib.metadata.metadata('pkg')['Summary']\n")
    (root / "tests" / "test_about.py").write_text("from pkg.about import about\n\n\ndef test_about():\n"
                                                  "    assert about()\n")
    (root / "tests" / "test_meta.py").write_text("import tomllib\n\n\ndef test_summary():\n"
                                                 "    with open('pyproject.toml', 'rb') as fh:\n"
                                                 "        assert len(tomllib.load(fh)['project']['description']) < 512\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_area": {"pkg/lib.py": {2}, "tests/test_lib.py": {5}},
                                        "tests/test_meta.py::test_summary": {"tests/test_meta.py": {5}},
                                        "tests/test_helper.py::test_helper": {"pkg/meta.py": {5, 6},
                                                                              "tests/test_helper.py": {5}},
                                        "tests/test_installed.py::test_installed": {"tests/test_installed.py": {5}},
                                        "tests/test_about.py::test_about": {"pkg/about.py": {5},
                                                                            "tests/test_about.py": {5}}})
    def disk(p: str):
        f = root / p
        return f.read_text() if f.is_file() else None

    def sel(old: str, new: str):
        return test_impact.select_tests(graph, {path: [(1, 1)]}, source_root=lambda p: new if p == path else disk(p),
                                        old_root={path: old}.get)

    # only what may read its metadata: the tests whose files name it, and those running code naming it
    reader = ["tests/test_about.py::test_about", "tests/test_helper.py::test_helper",
              "tests/test_installed.py::test_installed", "tests/test_meta.py::test_summary"]
    meta = sel(PEP621, _edit(PEP621, *META_ONLY[0][2]))
    assert (sorted(meta.tests), meta.run_all) == (reader, [])
    meta = sel(POETRY, _edit(POETRY, *META_ONLY[3][2]))
    assert (sorted(meta.tests), meta.run_all) == (reader, [])
    other = sel(PEP621.replace('name = "pkg"', 'name = "other"'),  # (another distribution's metadata)
                _edit(PEP621, *META_ONLY[0][2]).replace('name = "pkg"', 'name = "other"'))
    assert sorted(other.tests) == ["tests/test_helper.py::test_helper", "tests/test_meta.py::test_summary"]
    before = test_impact.select_tests(graph, {path: [(1, 1)]})  # (no sides to compare: as before this rule)
    assert before.run_all == [path]  # (pkg/ holds no test: the climb reaches the root)
    for new in (_edit(PEP621, *RUN_ALL[0][2]), _edit(PEP621, *RUN_ALL[1][2]),
                PEP621.replace('version = "1.0.0"', 'version = 1.0.0"')):
        got = sel(PEP621, new)
        assert (sorted(got.tests), got.run_all) == (sorted(before.tests), before.run_all)


def test_a_conftest_fixture_reading_installed_metadata_selects_the_tests_below_it(graph, tmp_path):
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def area(w, h):\n    return w * h\n")
    (root / "tests" / "sub").mkdir(parents=True)
    (root / "tests" / "sub" / "conftest.py").write_text(
        "import pytest\nfrom importlib import metadata\n\n\n@pytest.fixture\ndef summary():\n"
        "    return metadata.metadata('pkg')['Summary']\n")
    (root / "tests" / "sub" / "test_s.py").write_text("def test_s(summary):\n    assert summary\n")
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import area\n\n\ndef test_area():\n"
                                                "    assert area(2, 2) == 4\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_area": {"pkg/lib.py": {2}, "tests/test_lib.py": {5}},
                                        "tests/sub/test_s.py::test_s": {"tests/sub/test_s.py": {2}}})
    new = _edit(PEP621, *META_ONLY[0][2])

    def disk(p: str):
        f = root / p
        return f.read_text() if f.is_file() else None

    got = test_impact.select_tests(graph, {"pyproject.toml": [(1, 1)]},
                                   source_root=lambda p: new if p == "pyproject.toml" else disk(p),
                                   old_root={"pyproject.toml": PEP621}.get)
    assert (sorted(got.tests), got.run_all) == (["tests/sub/test_s.py::test_s"], [])
    # a file of the graph's that can't be read: as before the rule (every test, here)
    unread = test_impact.select_tests(graph, {"pyproject.toml": [(1, 1)]},
                                      source_root=lambda p: new if p == "pyproject.toml" else (
                                          None if p == "tests/sub/conftest.py" else disk(p)),
                                      old_root={"pyproject.toml": PEP621}.get)
    assert unread.run_all == ["pyproject.toml"]
    (root / "tests" / "reader.js").write_text("const fs = require('fs');\nfs.readFileSync('pyproject.toml');\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    unread_js = test_impact.select_tests(graph, {"pyproject.toml": [(1, 1)]},
                                         source_root=lambda p: new if p == "pyproject.toml" else (
                                             None if p.endswith(".js") else disk(p)),
                                         old_root={"pyproject.toml": PEP621}.get)
    assert unread_js.run_all == ["pyproject.toml"]  # (one of another language, too)


def test_a_pyproject_in_test_data_selects_as_before(graph, tmp_path):
    """A pyproject.toml under a test-data folder is a fixture a test may read whole: a metadata-only
    edit to it selects what any change to it did (its folder's tests), not nothing."""
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lib.py").write_text("def area(w, h):\n    return w * h\n")
    (root / "tests" / "data").mkdir(parents=True)
    (root / "tests" / "test_lib.py").write_text("from pkg.lib import area\n\n\ndef test_area():\n"
                                                "    assert area(2, 2) == 4\n")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {"tests/test_lib.py::test_area": {"pkg/lib.py": {2}, "tests/test_lib.py": {5}}})
    path = "tests/data/pyproject.toml"
    new = _edit(PEP621, *META_ONLY[0][2])
    got = test_impact.select_tests(graph, {path: [(1, 1)]}, source_root={path: new}.get, old_root={path: PEP621}.get)
    before = test_impact.select_tests(graph, {path: [(1, 1)]})
    assert (sorted(got.tests), got.run_all) == (sorted(before.tests), before.run_all)
    assert got.tests or got.run_all
