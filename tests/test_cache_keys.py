"""uv's cache keys cover every file a package ships, so an edit is never hidden by a stale build.

For a local directory uv rebuilds only when a cache key changes, and its default key is
`pyproject.toml` alone: `uv tool install --force .` then installs the old code after an edit.
"""

import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = sorted(p.parent for p in (ROOT / "packages").glob("*/pyproject.toml"))


def _keys(folder: Path) -> list[dict]:
    return tomllib.loads((folder / "pyproject.toml").read_text())["tool"]["uv"]["cache-keys"]


@pytest.mark.parametrize("folder", [ROOT, *PACKAGES], ids=lambda p: p.name)
def test_a_commit_or_a_metadata_edit_rebuilds(folder):
    keys = _keys(folder)
    for key in ({"file": "pyproject.toml"}, {"file": "README.md"}, {"git": {"commit": True}}):
        assert key in keys


@pytest.mark.parametrize("folder", PACKAGES, ids=lambda p: p.name)
def test_an_edit_to_any_shipped_file_rebuilds(folder):
    watched = {p for key in _keys(folder) if "file" in key for p in folder.glob(key["file"])}
    # Not what git ignores: `__pycache__`, and the C# extractor's local `bin/` and `obj/`, never ship.
    listed = subprocess.run(["git", "ls-files", "-coz", "--exclude-standard", "src"], cwd=folder,
                            check=True, capture_output=True, text=True, encoding="utf-8").stdout.split("\0")
    shipped = {folder / name for name in listed if (folder / name).is_file()}
    assert shipped
    missing = sorted(str(p.relative_to(folder)) for p in shipped - watched)
    assert not missing, "add their file type to cache-keys in every packages/*/pyproject.toml"
