"""Repair issues and flows for Alexa Media Player."""

from __future__ import annotations

import json
from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
import voluptuous as vol

from .const import DOMAIN, STALE_ENTITIES_ISSUE_PREFIX

STALE_ENTITY_SCAN_DELAY = 60.0
_DISPLAY_ENTITY_SUFFIXES = (
    "_display_power",
    "_adaptive_brightness",
    "_display_brightness",
)
_KIDS_ENTITY_SUFFIXES = (
    "_amazon_kids",
    "_amazon_kids_switch",
    "_amazon_kids_profile",
)


def _is_entity_active(hass: HomeAssistant, entity_id: str, domain: str) -> bool:
    """Return whether an entity is currently provided by its loaded platform."""
    component = hass.data.get(DATA_INSTANCES, {}).get(domain)
    return component is not None and component.get_entity(entity_id) is not None


def _stale_entity_issue_id(config_entry) -> str:
    """Return the repair issue id for one config entry's stale entities."""
    return f"{STALE_ENTITIES_ISSUE_PREFIX}{config_entry.entry_id}"


def _entity_discovery_pending(runtime_data, config_entry, registry_entry) -> bool:
    """Return whether the entity belongs to discovery that has not settled."""
    if runtime_data is None:
        return False
    pending_platforms = runtime_data.get("dependent_platform_refresh_pending")
    if (
        isinstance(pending_platforms, (set, list, tuple))
        and registry_entry.domain in pending_platforms
    ):
        return True
    unique_id = registry_entry.unique_id
    if not isinstance(unique_id, str):
        return False
    alexa_lists = runtime_data.get("alexa_lists")
    if (
        alexa_lists is not None
        and getattr(alexa_lists, "discovery_pending", False)
        and unique_id.startswith(f"{config_entry.entry_id}_list_")
    ):
        return True
    kids_state = runtime_data.get("amazon_kids")
    if (
        kids_state is not None
        and getattr(kids_state, "discovery_pending", False)
        and unique_id.endswith(_KIDS_ENTITY_SUFFIXES)
    ):
        return True
    return bool(
        (
            runtime_data.get("display_setup_tasks")
            or runtime_data.get("display_probe_pending")
            or runtime_data.get("display_reload_unsub") is not None
        )
        and unique_id.endswith(_DISPLAY_ENTITY_SUFFIXES)
    )


def _stale_entities_for_entry(hass: HomeAssistant, config_entry) -> dict[str, str]:
    """Return enabled entity registry entries not provided in this setup."""
    registry = er.async_get(hass)
    runtime_data = getattr(config_entry, "runtime_data", None)
    stale: dict[str, str] = {}
    for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if entry.platform != DOMAIN or entry.disabled_by is not None:
            continue
        if _is_entity_active(hass, entry.entity_id, entry.domain):
            continue
        if not isinstance(entry.unique_id, str) or not entry.unique_id:
            continue
        if _entity_discovery_pending(runtime_data, config_entry, entry):
            continue
        stale[entry.entity_id] = entry.unique_id
    return stale


def _platform_loads_pending(runtime_data) -> bool:
    """Return whether tracked platform-loading tasks are still running."""
    tasks = runtime_data.get("platform_load_tasks")
    if not isinstance(tasks, (set, list, tuple)):
        return False
    return any(not task.done() for task in tasks)


def _stale_entity_scan_ready(config_entry) -> bool:
    """Return whether setup finished enough to judge entities."""
    runtime_data = getattr(config_entry, "runtime_data", None)
    if runtime_data is None:
        return False
    if _platform_loads_pending(runtime_data):
        return False
    if not runtime_data.get("platforms_forwarded"):
        return False
    return not runtime_data.get("should_get_network", True)


@callback
def async_refresh_stale_entities_issue(hass: HomeAssistant, config_entry) -> None:
    """Create, update, or delete the repair issue for stale entities."""
    if not _stale_entity_scan_ready(config_entry):
        return
    if hass.config_entries.async_get_entry(config_entry.entry_id) is not config_entry:
        return
    stale = _stale_entities_for_entry(hass, config_entry)
    issue_id = _stale_entity_issue_id(config_entry)
    if not stale:
        async_delete_issue(hass, DOMAIN, issue_id)
        return
    stale_ids = sorted(stale)
    entities_text = ", ".join(stale_ids)
    async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=False,
        issue_domain=DOMAIN,
        severity=IssueSeverity.WARNING,
        translation_key="stale_entities",
        translation_placeholders={
            "count": str(len(stale_ids)),
            "entities": entities_text,
        },
        data={
            "entry_id": config_entry.entry_id,
            "entity_ids": ",".join(stale_ids),
            "entity_unique_ids": json.dumps(
                {entity_id: stale[entity_id] for entity_id in stale_ids}
            ),
        },
    )


@callback
def cancel_stale_entities_scan(account_data: dict[str, Any]) -> None:
    """Cancel a pending delayed stale-entity scan."""
    unsub = account_data.pop("stale_entity_scan_unsub", None)
    if callable(unsub):
        unsub()


@callback
def schedule_stale_entities_scan(
    hass: HomeAssistant, config_entry, account_data: dict[str, Any]
) -> None:
    """Schedule one delayed generic stale-entity scan after setup."""
    if not isinstance(hass, HomeAssistant):
        return
    cancel_stale_entities_scan(account_data)

    @callback
    def _scan(_now) -> None:
        account_data.pop("stale_entity_scan_unsub", None)
        if getattr(config_entry, "runtime_data", None) is not account_data:
            return
        if (
            hass.config_entries.async_get_entry(config_entry.entry_id)
            is not config_entry
        ):
            return
        async_refresh_stale_entities_issue(hass, config_entry)

    account_data["stale_entity_scan_unsub"] = async_call_later(
        hass,
        STALE_ENTITY_SCAN_DELAY,
        HassJob(_scan, "Alexa Media stale entity scan", cancel_on_shutdown=True),
    )


class StaleEntitiesRepairFlow(RepairsFlow):
    """Remove entity registry entries no longer provided by the integration."""

    def __init__(self, entry_id: str, targets: dict[str, str]) -> None:
        """Initialize the repair flow."""
        self._entry_id = entry_id
        self._targets = targets

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Start the repair flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Confirm removal of stale entities from the registry."""
        if user_input is not None:
            config_entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if config_entry is None:
                return self.async_create_entry(data={})
            if not _stale_entity_scan_ready(config_entry):
                return self.async_abort(reason="discovery_pending")
            runtime_data = getattr(config_entry, "runtime_data", None)
            if not (runtime_data and runtime_data.get("platforms_forwarded")):
                return self.async_abort(reason="discovery_pending")
            registry = er.async_get(self.hass)
            targets = []
            for entity_id, unique_id in self._targets.items():
                entry = registry.async_get(entity_id)
                if (
                    entry is None
                    or entry.platform != DOMAIN
                    or entry.config_entry_id != self._entry_id
                    or entry.unique_id != unique_id
                    or entry.disabled_by is not None
                ):
                    continue
                if _entity_discovery_pending(runtime_data, config_entry, entry):
                    return self.async_abort(reason="discovery_pending")
                if _is_entity_active(self.hass, entity_id, entry.domain):
                    continue
                targets.append(entity_id)
            for entity_id in targets:
                registry.async_remove(entity_id)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "count": str(len(self._targets)),
                "entities": ", ".join(self._targets),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create a repair flow for one of this integration's issues."""
    if not issue_id.startswith(STALE_ENTITIES_ISSUE_PREFIX) or not isinstance(
        data, dict
    ):
        raise ValueError(f"Unknown repair issue: {issue_id}")
    entry_id = data.get("entry_id")
    raw_entity_ids = data.get("entity_ids")
    raw_unique_ids = data.get("entity_unique_ids")
    if (
        not isinstance(entry_id, str)
        or not isinstance(raw_entity_ids, str)
        or not isinstance(raw_unique_ids, str)
    ):
        raise ValueError(f"Invalid repair data for {issue_id}")
    entity_ids = [entity_id for entity_id in raw_entity_ids.split(",") if entity_id]
    try:
        unique_ids = json.loads(raw_unique_ids)
    except (TypeError, ValueError) as err:
        raise ValueError(f"Invalid repair data for {issue_id}") from err
    if (
        not entity_ids
        or not isinstance(unique_ids, dict)
        or set(unique_ids) != set(entity_ids)
        or not all(
            isinstance(entity_id, str) and isinstance(unique_id, str)
            for entity_id, unique_id in unique_ids.items()
        )
    ):
        raise ValueError(f"Invalid repair data for {issue_id}")
    return StaleEntitiesRepairFlow(
        entry_id, {entity_id: unique_ids[entity_id] for entity_id in entity_ids}
    )
