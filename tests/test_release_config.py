"""Guard the semantic-release configuration against silent version misses."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"
MANIFEST = Path("custom_components/alexa_media/manifest.json")

# python-semantic-release 10 ignores unknown keys without a warning, so a stale
# name here silently stops the version from being written.
DEAD_KEYS = {
    "branch",
    "changelog_sections",
    "commit_subject",
    "upload_to_pypi",
    "upload_to_release",
}


def semantic_release_config() -> dict:
    """Return the [tool.semantic_release] table."""
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"][
        "semantic_release"
    ]


def configured_locations() -> list[tuple[str, str]]:
    """Return every (path, key) pair semantic-release writes a version into."""
    config = semantic_release_config()
    locations = []
    for entry in config.get("version_toml", []):
        path, _, key = entry.partition(":")
        locations.append((path, key))
    for entry in config.get("version_variables", []):
        path, _, key = entry.partition(":")
        locations.append((path, key))
    return locations


def test_version_locations_exist():
    """A missing file aborts the release after it has already tagged."""
    missing = [
        path for path, _ in configured_locations() if not (REPO_ROOT / path).is_file()
    ]

    assert missing == []


@pytest.mark.parametrize(
    ("path", "key"),
    configured_locations(),
    ids=[f"{path}:{key}" for path, key in configured_locations()],
)
def test_version_location_is_writable(path, key):
    """A missing key is skipped silently, so the bump never happens."""
    if path == str(MANIFEST):
        assert key == "version"
        assert "version" in json.loads((REPO_ROOT / path).read_text(encoding="utf-8"))
        return

    assert path == "pyproject.toml"
    assert key == "tool.poetry.version"
    assert tomllib.loads((REPO_ROOT / path).read_text(encoding="utf-8"))["tool"][
        "poetry"
    ]["version"]


def test_manifest_is_a_version_location():
    """The manifest is what Home Assistant displays, so it must be bumped."""
    assert (str(MANIFEST), "version") in configured_locations()


def test_release_branch_is_declared():
    """Releases only happen on a branch matched by a release group."""
    config = semantic_release_config()
    matches = [group.get("match", "") for group in config.get("branches", {}).values()]

    assert any(re.match(pattern, "master") for pattern in matches)


def test_no_dead_keys_remain():
    """Keys PSR 10 dropped must not linger and look like they still work."""
    assert DEAD_KEYS & set(semantic_release_config()) == set()
