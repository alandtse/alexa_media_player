"""Tests for generic stale-entity repair issues and flows."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.issue_registry import IssueSeverity
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alexa_media import repairs as repairs_platform
from custom_components.alexa_media.const import (
    CONF_EXTENDED_ENTITY_DISCOVERY,
    DOMAIN,
    STALE_ENTITIES_ISSUE_PREFIX,
)
from custom_components.alexa_media.repairs import (
    StaleEntitiesRepairFlow,
    _entity_discovery_pending,
    async_create_fix_flow,
    async_refresh_stale_entities_issue,
    cancel_stale_entities_scan,
    schedule_stale_entities_scan,
)

EMAIL = "test@example.com"  # noqa: S105
ISSUE_PREFIX = STALE_ENTITIES_ISSUE_PREFIX


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


def _entry(hass, entry_id="entry"):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        data={"email": EMAIL, CONF_EXTENDED_ENTITY_DISCOVERY: False},
        options={},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = {"should_get_network": False, "platforms_forwarded": True}
    return entry


def _registry_entity(hass, entry, domain, platform, unique_id, object_id=None):
    registry = er.async_get(hass)
    return registry.async_get_or_create(
        domain,
        platform,
        unique_id,
        config_entry=entry,
        suggested_object_id=object_id or f"{domain}_{unique_id}",
    )


def _mock_components(hass, active_entity_ids):
    """Install entity components that report only the given active IDs."""

    def component():
        comp = MagicMock()
        comp.get_entity.side_effect = lambda entity_id: (
            object() if entity_id in active_entity_ids else None
        )
        return comp

    hass.data.setdefault(DATA_INSTANCES, {}).clear()
    hass.data[DATA_INSTANCES].update(
        {
            "switch": component(),
            "sensor": component(),
            "number": component(),
            "binary_sensor": component(),
            "light": component(),
            "todo": component(),
        }
    )


@pytest.mark.asyncio
async def test_refresh_stale_entities_issue_finds_all_unprovided_entities(hass):
    """Stale enabled entities from every domain are reported together."""
    entry = _entry(hass)
    registry = er.async_get(hass)
    active = _registry_entity(
        hass, entry, "switch", DOMAIN, "active-id", "active_entity"
    )
    stale_switch = _registry_entity(
        hass, entry, "switch", DOMAIN, "stale-switch", "stale_switch"
    )
    stale_sensor = _registry_entity(
        hass, entry, "sensor", DOMAIN, "stale-sensor", "stale_sensor"
    )
    disabled = _registry_entity(
        hass, entry, "switch", DOMAIN, "disabled-id", "disabled_entity"
    )
    registry.async_update_entity(
        disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    _registry_entity(
        hass, entry, "switch", "other-platform", "foreign-platform", "foreign_platform"
    )
    other_entry = _entry(hass, "other-entry")
    _registry_entity(
        hass, other_entry, "switch", DOMAIN, "other-entry-id", "other_entry_entity"
    )
    _mock_components(hass, {active.entity_id})

    async_refresh_stale_entities_issue(hass, entry)

    issue_id = f"{ISSUE_PREFIX}{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable is True
    assert issue.severity is IssueSeverity.WARNING
    assert issue.translation_key == "stale_entities"
    assert issue.translation_placeholders["count"] == "2"
    expected = {
        stale_switch.entity_id: "stale-switch",
        stale_sensor.entity_id: "stale-sensor",
    }
    assert json.loads(issue.data["entity_unique_ids"]) == expected
    assert set(issue.data["entity_ids"].split(",")) == set(expected)
    assert set(issue.translation_placeholders["entities"].split(", ")) == set(expected)
    assert issue.data["entry_id"] == entry.entry_id
    assert registry.async_get(stale_switch.entity_id) is not None
    assert registry.async_get(disabled.entity_id) is not None

    # Reporting them as active clears the issue without deleting entities.
    _mock_components(
        hass, {active.entity_id, stale_switch.entity_id, stale_sensor.entity_id}
    )
    async_refresh_stale_entities_issue(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert registry.async_get(stale_switch.entity_id) is not None
    assert registry.async_get(stale_sensor.entity_id) is not None


@pytest.mark.asyncio
async def test_refresh_stale_entities_issue_deletes_existing_empty_issue(hass):
    """An issue with no remaining stale entries is removed."""
    entry = _entry(hass)
    issue_id = f"{ISSUE_PREFIX}{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key="stale_entities",
    )
    _mock_components(hass, set())

    async_refresh_stale_entities_issue(hass, entry)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_refresh_stale_entities_issue_waits_for_network_discovery(hass):
    """Scans wait for network discovery but not unrelated notification work."""
    entry = _entry(hass)
    _registry_entity(hass, entry, "switch", DOMAIN, "stale-id", "stale_entity")
    _mock_components(hass, set())
    issue_id = f"{ISSUE_PREFIX}{entry.entry_id}"

    entry.runtime_data["should_get_network"] = True
    async_refresh_stale_entities_issue(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    entry.runtime_data["should_get_network"] = False
    pending_task = MagicMock()
    pending_task.done.return_value = False
    entry.runtime_data["notifications_init_task"] = pending_task
    entry.runtime_data["notifications_refresh_task"] = pending_task
    async_refresh_stale_entities_issue(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


@pytest.mark.asyncio
async def test_refresh_stale_entities_issue_skips_incomplete_context(hass):
    """Unloaded, detached, or non-HA contexts cannot create issues."""
    entry = _entry(hass)
    _registry_entity(hass, entry, "switch", DOMAIN, "stale-id", "stale_entity")
    entry.runtime_data = None
    async_refresh_stale_entities_issue(hass, entry)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PREFIX}{entry.entry_id}")
        is None
    )

    # Not registered in hass.config_entries.
    detached_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="detached",
        data={"email": EMAIL},
        options={},
    )
    detached_entry.runtime_data = {
        "should_get_network": False,
        "platforms_forwarded": True,
    }
    async_refresh_stale_entities_issue(hass, detached_entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PREFIX}detached") is None


@pytest.mark.asyncio
async def test_refresh_stale_entities_issue_skips_pending_discovery_families(hass):
    """Pending discovery hides only its own entities from the issue."""
    entry = _entry(hass)
    registry = er.async_get(hass)
    stale_switch = _registry_entity(
        hass, entry, "switch", DOMAIN, "stale-switch", "stale_switch"
    )
    stale_list = _registry_entity(
        hass,
        entry,
        "todo",
        DOMAIN,
        f"{entry.entry_id}_list_shop",
        "list_entity",
    )
    stale_list_sensor = _registry_entity(
        hass,
        entry,
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_list_shop_last_read",
        "list_sensor",
    )
    stale_kids = _registry_entity(
        hass, entry, "binary_sensor", DOMAIN, "SERIAL_amazon_kids", "kids_sensor"
    )
    stale_kids_switch = _registry_entity(
        hass,
        entry,
        "switch",
        DOMAIN,
        "SERIAL_amazon_kids_switch",
        "kids_switch",
    )
    stale_display_switch = _registry_entity(
        hass, entry, "switch", DOMAIN, "SERIAL_display_power", "display_switch"
    )
    stale_display_number = _registry_entity(
        hass,
        entry,
        "number",
        DOMAIN,
        "SERIAL_display_brightness",
        "display_number",
    )
    stale_ids = {
        entity.entity_id
        for entity in (
            stale_switch,
            stale_list,
            stale_list_sensor,
            stale_kids,
            stale_kids_switch,
            stale_display_switch,
            stale_display_number,
        )
    }
    _mock_components(hass, set())
    issue_id = f"{ISSUE_PREFIX}{entry.entry_id}"

    def reported_ids() -> set[str]:
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        if issue is None:
            return set()
        return set(json.loads(issue.data["entity_unique_ids"]))

    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids

    lists = SimpleNamespace(discovery_pending=True)
    entry.runtime_data["alexa_lists"] = lists
    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids - {
        stale_list.entity_id,
        stale_list_sensor.entity_id,
    }
    lists.discovery_pending = False
    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids

    kids = SimpleNamespace(discovery_pending=True)
    entry.runtime_data["amazon_kids"] = kids
    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids - {
        stale_kids.entity_id,
        stale_kids_switch.entity_id,
    }
    kids.discovery_pending = False
    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids

    display_ids = {stale_display_switch.entity_id, stale_display_number.entity_id}
    for key, value in (
        ("display_setup_tasks", {MagicMock()}),
        ("display_probe_pending", {"SERIAL"}),
        ("display_reload_unsub", MagicMock()),
    ):
        entry.runtime_data[key] = value
        async_refresh_stale_entities_issue(hass, entry)
        assert reported_ids() == stale_ids - display_ids
        entry.runtime_data.pop(key)
    async_refresh_stale_entities_issue(hass, entry)
    assert reported_ids() == stale_ids

    # Non-string registry IDs and missing runtime data are ignored defensively.
    assert not _entity_discovery_pending(
        None, entry, SimpleNamespace(unique_id="stale-switch")
    )
    assert not _entity_discovery_pending(
        entry.runtime_data, entry, SimpleNamespace(unique_id=1)
    )
    assert registry.async_get(stale_switch.entity_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("unique_id", ["", None])
async def test_refresh_stale_entities_issue_skips_registry_entries_without_unique_id(
    hass, unique_id
):
    """Registry entries without a usable unique ID are never reported stale."""
    entry = _entry(hass)
    _mock_components(hass, set())
    registry_entry = SimpleNamespace(
        platform=DOMAIN,
        disabled_by=None,
        entity_id="switch.blank",
        domain="switch",
        unique_id=unique_id,
    )
    with patch.object(
        repairs_platform.er,
        "async_entries_for_config_entry",
        return_value=[registry_entry],
    ):
        async_refresh_stale_entities_issue(hass, entry)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PREFIX}{entry.entry_id}")
        is None
    )


@pytest.mark.asyncio
async def test_schedule_stale_entities_scan_runs_and_cancels(hass):
    """The delayed scan callback rechecks ownership before refreshing."""
    entry = _entry(hass)
    account = entry.runtime_data
    first_unsub = MagicMock()
    second_unsub = MagicMock()
    third_unsub = MagicMock()
    fourth_unsub = MagicMock()
    with (
        patch.object(
            repairs_platform,
            "async_call_later",
            side_effect=[first_unsub, second_unsub, third_unsub, fourth_unsub],
        ) as later,
        patch.object(repairs_platform, "async_refresh_stale_entities_issue") as refresh,
    ):
        schedule_stale_entities_scan(hass, entry, account)
        callback = later.call_args.args[2]
        assert account["stale_entity_scan_unsub"] is first_unsub

        # Re-scheduling cancels the previous timer.
        schedule_stale_entities_scan(hass, entry, account)
        first_unsub.assert_called_once()
        callback = later.call_args.args[2]
        callback.target(None)
        refresh.assert_called_once_with(hass, entry)
        assert "stale_entity_scan_unsub" not in account

        # A detached runtime or removed entry is ignored by a late callback.
        entry.runtime_data = None
        schedule_stale_entities_scan(hass, entry, account)
        later.call_args.args[2].target(None)
        refresh.assert_called_once_with(hass, entry)

        entry.runtime_data = account
        with patch.object(hass.config_entries, "async_get_entry", return_value=None):
            schedule_stale_entities_scan(hass, entry, account)
            later.call_args.args[2].target(None)
        refresh.assert_called_once_with(hass, entry)

        cancel_stale_entities_scan(account)
        cancel_stale_entities_scan(account)
        account["stale_entity_scan_unsub"] = third_unsub
        cancel_stale_entities_scan(account)
        third_unsub.assert_called_once()
        assert "stale_entity_scan_unsub" not in account

        # Non-runtime test mocks do not schedule timers.
        call_count = later.call_count
        schedule_stale_entities_scan(MagicMock(), entry, account)
        assert later.call_count == call_count


@pytest.mark.asyncio
async def test_stale_entities_repair_flow_revalidates_before_removal(hass):
    """Only entities still inactive and owned by this entry are removed."""
    entry = _entry(hass)
    other_entry = _entry(hass, "other-entry")
    stale_switch = _registry_entity(
        hass, entry, "switch", DOMAIN, "stale-switch", "stale_switch"
    )
    stale_sensor = _registry_entity(
        hass, entry, "sensor", DOMAIN, "stale-sensor", "stale_sensor"
    )
    active = _registry_entity(
        hass, entry, "switch", DOMAIN, "active-id", "active_entity"
    )
    wrong_unique = _registry_entity(
        hass, entry, "switch", DOMAIN, "wrong-id", "wrong_entity"
    )
    disabled = _registry_entity(
        hass, entry, "switch", DOMAIN, "disabled-id", "disabled_entity"
    )
    er.async_get(hass).async_update_entity(
        disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    foreign_platform = _registry_entity(
        hass, entry, "switch", "other-platform", "foreign-platform", "foreign_entity"
    )
    foreign_entry = _registry_entity(
        hass, other_entry, "switch", DOMAIN, "other-entry-id", "other_entry_entity"
    )
    _mock_components(hass, {active.entity_id})
    targets = {
        stale_switch.entity_id: "stale-switch",
        stale_sensor.entity_id: "stale-sensor",
        active.entity_id: "active-id",
        wrong_unique.entity_id: "not-the-registry-unique-id",
        disabled.entity_id: "disabled-id",
        foreign_platform.entity_id: "foreign-platform",
        foreign_entry.entity_id: "other-entry-id",
    }
    flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_PREFIX}{entry.entry_id}",
        {
            "entry_id": entry.entry_id,
            "entity_ids": ",".join([*targets, "switch.missing"]),
            "entity_unique_ids": json.dumps({**targets, "switch.missing": "missing"}),
        },
    )
    assert isinstance(flow, StaleEntitiesRepairFlow)
    flow.hass = hass

    form = await flow.async_step_init()
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "confirm"
    assert form["description_placeholders"]["count"] == "8"

    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    registry = er.async_get(hass)
    assert registry.async_get(stale_switch.entity_id) is None
    assert registry.async_get(stale_sensor.entity_id) is None
    assert registry.async_get(active.entity_id) is not None
    assert registry.async_get(wrong_unique.entity_id) is not None
    assert registry.async_get(disabled.entity_id) is not None
    assert registry.async_get(foreign_platform.entity_id) is not None
    assert registry.async_get(foreign_entry.entity_id) is not None


@pytest.mark.asyncio
async def test_repair_defers_pending_platform_and_setup_completion(hass):
    """Pending platform retries and incomplete setup defer removal."""
    entry = _entry(hass)
    stale = _registry_entity(
        hass, entry, "sensor", DOMAIN, "stale-sensor", "stale_sensor"
    )
    _mock_components(hass, set())
    entry.runtime_data["dependent_platform_refresh_pending"] = {"sensor"}

    async_refresh_stale_entities_issue(hass, entry)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PREFIX}{entry.entry_id}")
        is None
    )

    flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_PREFIX}{entry.entry_id}",
        {
            "entry_id": entry.entry_id,
            "entity_ids": stale.entity_id,
            "entity_unique_ids": json.dumps({stale.entity_id: "stale-sensor"}),
        },
    )
    flow.hass = hass
    await flow.async_step_init()
    result = await flow.async_step_confirm({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "discovery_pending"
    assert er.async_get(hass).async_get(stale.entity_id) is not None

    entry.runtime_data["dependent_platform_refresh_pending"] = set()
    entry.runtime_data.pop("platforms_forwarded")
    result = await flow.async_step_confirm({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "discovery_pending"
    assert er.async_get(hass).async_get(stale.entity_id) is not None

    entry.runtime_data["platforms_forwarded"] = True
    pending_task = MagicMock()
    pending_task.done.return_value = False
    entry.runtime_data["platform_load_tasks"] = {pending_task}
    result = await flow.async_step_confirm({})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "discovery_pending"
    pending_task.done.return_value = True
    result = await flow.async_step_confirm({})
    assert result["type"] == FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_stale_entities_repair_flow_aborts_while_discovery_pending(hass):
    """Repair confirmation waits until discovery and background tasks finish."""
    entry = _entry(hass)
    stale = _registry_entity(hass, entry, "switch", DOMAIN, "stale-id", "stale_entity")
    flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_PREFIX}{entry.entry_id}",
        {
            "entry_id": entry.entry_id,
            "entity_ids": stale.entity_id,
            "entity_unique_ids": json.dumps({stale.entity_id: "stale-id"}),
        },
    )
    flow.hass = hass
    await flow.async_step_init()
    entry.runtime_data["should_get_network"] = True
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "discovery_pending"
    assert er.async_get(hass).async_get(stale.entity_id) is not None

    entry.runtime_data["should_get_network"] = False
    stale_list = _registry_entity(
        hass,
        entry,
        "todo",
        DOMAIN,
        f"{entry.entry_id}_list_shop",
        "list_entity",
    )
    entry.runtime_data["alexa_lists"] = SimpleNamespace(discovery_pending=True)
    pending_flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_PREFIX}{entry.entry_id}",
        {
            "entry_id": entry.entry_id,
            "entity_ids": f"{stale.entity_id},{stale_list.entity_id}",
            "entity_unique_ids": json.dumps(
                {
                    stale.entity_id: "stale-id",
                    stale_list.entity_id: f"{entry.entry_id}_list_shop",
                }
            ),
        },
    )
    pending_flow.hass = hass
    result = await pending_flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "discovery_pending"
    assert er.async_get(hass).async_get(stale.entity_id) is not None
    assert er.async_get(hass).async_get(stale_list.entity_id) is not None

    # A since-removed config entry closes the repair flow cleanly.
    missing_flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_PREFIX}missing-entry",
        {
            "entry_id": "missing-entry",
            "entity_ids": stale.entity_id,
            "entity_unique_ids": json.dumps({stale.entity_id: "stale-id"}),
        },
    )
    missing_flow.hass = hass
    result = await missing_flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert er.async_get(hass).async_get(stale.entity_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_id", "data"),
    [
        ("other_issue", {"entry_id": "entry", "entity_ids": "switch.one"}),
        (f"{ISSUE_PREFIX}entry", None),
        (f"{ISSUE_PREFIX}entry", {"entry_id": "entry", "entity_ids": 1}),
        (f"{ISSUE_PREFIX}entry", {"entry_id": "entry"}),
        (f"{ISSUE_PREFIX}entry", {"entry_id": "entry", "entity_ids": "switch.one"}),
        (
            f"{ISSUE_PREFIX}entry",
            {
                "entry_id": "entry",
                "entity_ids": "switch.one",
                "entity_unique_ids": "not-json",
            },
        ),
        (
            f"{ISSUE_PREFIX}entry",
            {
                "entry_id": "entry",
                "entity_ids": "switch.one",
                "entity_unique_ids": "[]",
            },
        ),
        (
            f"{ISSUE_PREFIX}entry",
            {
                "entry_id": "entry",
                "entity_ids": "switch.one",
                "entity_unique_ids": '{"switch.other": "u"}',
            },
        ),
        (
            f"{ISSUE_PREFIX}entry",
            {
                "entry_id": "entry",
                "entity_ids": "switch.one",
                "entity_unique_ids": '{"switch.one": 1}',
            },
        ),
        (
            f"{ISSUE_PREFIX}entry",
            {
                "entry_id": "entry",
                "entity_ids": "",
                "entity_unique_ids": "{}",
            },
        ),
    ],
)
async def test_repair_flow_rejects_unknown_or_malformed_issue(issue_id, data):
    """Unknown issues and malformed data fail closed."""
    with pytest.raises(ValueError):
        await async_create_fix_flow(MagicMock(), issue_id, data)


def test_issue_prefix_is_shared_and_generic():
    """The repair prefix is not tied to a single feature."""
    assert ISSUE_PREFIX == "stale_entities_"


def test_repairs_platform_exposes_fix_flow_factory():
    """Home Assistant can discover the repairs platform callback."""
    assert callable(repairs_platform.async_create_fix_flow)
