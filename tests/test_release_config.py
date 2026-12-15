"""Guard the semantic-release configuration against silent version misses."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import tomllib

import pytest
import yaml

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


def matches_release_branch(pattern: str) -> bool:
    """Mirror PSR's branch match, including its plain-wildcard special case."""
    return bool(re.match(".*" if pattern == "*" else pattern, "master"))


def test_release_branch_is_declared():
    """Releases only happen on a branch matched by a release group."""
    config = semantic_release_config()
    matches = [group.get("match", "") for group in config.get("branches", {}).values()]

    assert any(matches_release_branch(pattern) for pattern in matches)


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("(main|master)", True),
        ("master", True),
        ("^m.*$", True),
        ("*", True),
        ("master-old", False),
        ("main", False),
    ],
)
def test_matches_release_branch(pattern, expected):
    """Guard the test's own mirror of PSR's matcher."""
    assert matches_release_branch(pattern) is expected


def test_no_dead_keys_remain():
    """Keys PSR 10 dropped must not linger and look like they still work."""
    assert DEAD_KEYS & set(semantic_release_config()) == set()


def test_ci_enforces_coverage_floor():
    """The workflow's pytest command must fail below the project coverage floor."""
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    )
    run_steps = [
        step["run"]
        for step in workflow["jobs"]["tests"]["steps"]
        if step.get("name") == "Run tests"
    ]
    assert len(run_steps) == 1

    commands = []
    pending = ""
    for line in run_steps[0].splitlines():
        stripped = line.strip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        commands.append((pending + stripped).strip())
        pending = ""
    assert not pending

    pytest_tokens = [
        tokens
        for command in commands
        if (tokens := shlex.split(command, comments=True))[:3]
        == ["poetry", "run", "pytest"]
    ]
    measured = []
    for tokens in pytest_tokens:
        for index, token in enumerate(tokens[3:], start=3):
            if token.startswith("--cov-fail-under="):
                measured.append(token.partition("=")[2])
            elif token == "--cov-fail-under":  # nosec B105
                assert index + 1 < len(tokens)
                measured.append(tokens[index + 1])
    assert measured, "the test workflow has no coverage floor"
    assert all(
        re.fullmatch(r"\d+(?:\.\d+)?", floor) and float(floor) >= 95
        for floor in measured
    )
