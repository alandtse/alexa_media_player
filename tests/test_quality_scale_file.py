"""Validate the integration quality-scale declaration."""

import json
from pathlib import Path

import yaml

COMPONENT = Path(__file__).parents[1] / "custom_components/alexa_media"
QUALITY_SCALE = COMPONENT / "quality_scale.yaml"
MANIFEST = COMPONENT / "manifest.json"

BRONZE_RULES = {
    "action-setup",
    "appropriate-polling",
    "brands",
    "common-modules",
    "config-flow",
    "config-flow-test-coverage",
    "dependency-transparency",
    "docs-actions",
    "docs-conditions",
    "docs-high-level-description",
    "docs-installation-instructions",
    "docs-removal-instructions",
    "docs-triggers",
    "entity-event-setup",
    "entity-unique-id",
    "has-entity-name",
    "runtime-data",
    "test-before-configure",
    "test-before-setup",
    "unique-config-entry",
}

ALL_RULES = BRONZE_RULES | {
    # Silver
    "action-exceptions",
    "config-entry-unloading",
    "docs-configuration-parameters",
    "docs-installation-parameters",
    "entity-unavailable",
    "integration-owner",
    "log-when-unavailable",
    "parallel-updates",
    "reauthentication-flow",
    "test-coverage",
    # Gold
    "devices",
    "diagnostics",
    "discovery",
    "discovery-update-info",
    "docs-data-update",
    "docs-examples",
    "docs-known-limitations",
    "docs-supported-devices",
    "docs-supported-functions",
    "docs-troubleshooting",
    "docs-use-cases",
    "dynamic-devices",
    "entity-category",
    "entity-device-class",
    "entity-disabled-by-default",
    "entity-translations",
    "exception-translations",
    "icon-translations",
    "reconfiguration-flow",
    "repair-issues",
    "stale-devices",
    # Platinum
    "async-dependency",
    "inject-websession",
    "strict-typing",
}


def _status(entry) -> str:
    return entry if isinstance(entry, str) else entry["status"]


def test_manifest_claims_bronze():
    """The manifest and the quality-scale file must agree on the tier."""
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["quality_scale"] == "bronze"


def test_quality_scale_lists_every_rule():
    """Hassfest rejects a file with missing or unknown rules."""
    rules = yaml.safe_load(QUALITY_SCALE.read_text(encoding="utf-8"))["rules"]
    assert set(rules) == ALL_RULES


def test_bronze_rules_are_done_or_exempt():
    """A Bronze claim needs every Bronze rule closed and exemptions justified."""
    rules = yaml.safe_load(QUALITY_SCALE.read_text(encoding="utf-8"))["rules"]
    for rule in BRONZE_RULES:
        entry = rules[rule]
        assert _status(entry) in {"done", "exempt"}, (rule, entry)
        if _status(entry) == "exempt":
            assert entry.get("comment"), rule


def test_all_rule_statuses_are_valid():
    """Every status is one of the three values the scale allows."""
    rules = yaml.safe_load(QUALITY_SCALE.read_text(encoding="utf-8"))["rules"]
    for rule, entry in rules.items():
        assert _status(entry) in {"done", "todo", "exempt"}, (rule, entry)
        if _status(entry) == "exempt":
            assert entry.get("comment"), rule
