"""Helpers for tests that need per-entry runtime data without a full setup."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.runtime_data import AlexaRuntimeData


def _resolve_entry(hass, entry_id: str) -> Any | None:
    """Return the installed fake entry with ``entry_id``, or ``None``."""
    for entry in getattr(hass, "_runtime_test_entries", []):
        if entry.entry_id == entry_id:
            return entry
    return None


def _runtime_entry(hass, email: str, url: str):
    """Return the fake entry that owns ``email`` on a mocked hass."""
    entries = list(getattr(hass, "_runtime_test_entries", []))
    for entry in entries:
        if entry.data.get("email") == email and entry.data.get(CONF_URL) == url:
            return entry, entries
    entry = SimpleNamespace(
        entry_id=f"entry_{email}_{url}",
        data={"email": email, CONF_URL: url},
        options={},
        unique_id=f"{email} - {url}",
        state=ConfigEntryState.LOADED,
        runtime_data=None,
    )
    entries.append(entry)
    return entry, entries


def install_account(
    hass,
    email: str,
    values: dict[str, Any] | None = None,
    url: str = "amazon.com",
) -> dict[str, Any]:
    """Attach a runtime record to a config entry for ``email``.

    The same dictionary is stored on the entry, so a test can mutate the
    account it created and the production lookup sees the change.

    On a mocked hass, ``async_get_entry`` now follows the fixture registry:
    use ``remove_account`` (or clear its ``side_effect``) instead of setting
    ``return_value`` to simulate a missing entry.
    """
    if isinstance(values, AlexaRuntimeData):
        runtime_data = values
    else:
        runtime_data = AlexaRuntimeData()
        source = values if values is not None else {}
        for key, value in source.items():
            if key in runtime_data.__dataclass_fields__ and key != "extra":
                setattr(runtime_data, key, value)
        # Keep the test's original dict as the extra view so later mutations
        # remain visible without a second copy.
        runtime_data.extra = source

    if isinstance(hass, HomeAssistant) and getattr(hass, "config_entries", None):
        unique_id = f"{email} - {url}"
        entry = next(
            (
                candidate
                for candidate in hass.config_entries.async_entries(DOMAIN)
                if candidate.unique_id == unique_id
            ),
            None,
        )
        if entry is None:
            entry = MockConfigEntry(
                domain=DOMAIN,
                data={"email": email, CONF_URL: url},
                options={},
                unique_id=unique_id,
            )
            entry.add_to_hass(hass)
        entry.runtime_data = runtime_data
        entry.mock_state(hass, ConfigEntryState.LOADED)
    else:
        if getattr(hass, "config_entries", None) is None:
            from unittest.mock import MagicMock

            hass.config_entries = MagicMock()
        entry, entries = _runtime_entry(hass, email, url)
        entry.runtime_data = runtime_data
        hass._runtime_test_entries = entries
        hass.config_entries.async_entries.return_value = entries
        hass.config_entries.async_get_entry.side_effect = (
            lambda entry_id: _resolve_entry(hass, entry_id)
        )

    # Services resolve the owning entry from the runtime record. A test that
    # supplied its own entry (for example with a non-loaded state) keeps it.
    if runtime_data.config_entry is None:
        runtime_data.config_entry = entry
    return runtime_data


def attach_account(entry, values: dict[str, Any] | None = None) -> AlexaRuntimeData:
    """Attach a runtime record to an existing entry object."""
    if isinstance(values, AlexaRuntimeData):
        runtime_data = values
    else:
        runtime_data = AlexaRuntimeData()
        source = values if values is not None else {}
        for key, value in source.items():
            if key in runtime_data.__dataclass_fields__ and key != "extra":
                setattr(runtime_data, key, value)
        runtime_data.extra = source
    runtime_data.config_entry = entry
    entry.runtime_data = runtime_data
    return runtime_data


def remove_account(hass, email: str, url: str | None = None) -> None:
    """Drop the runtime record for ``email`` and optional ``url``."""
    if isinstance(hass, HomeAssistant) and getattr(hass, "config_entries", None):
        for entry in list(hass.config_entries.async_entries(DOMAIN)):
            if entry.data.get("email") != email:
                continue
            if url is not None and entry.data.get(CONF_URL) != url:
                continue
            hass.config_entries._entries.pop(entry.entry_id, None)
        return

    entries = []
    for entry in getattr(hass, "_runtime_test_entries", []):
        if entry.data.get("email") != email:
            entries.append(entry)
            continue
        if url is not None and entry.data.get(CONF_URL) != url:
            entries.append(entry)
    hass._runtime_test_entries = entries
    hass.config_entries.async_entries.return_value = entries
