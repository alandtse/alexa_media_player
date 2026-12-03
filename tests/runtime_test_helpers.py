"""Helpers for tests that need per-entry runtime data without a full setup."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.config_entries import ConfigEntryState


def install_account(
    hass,
    email: str,
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach a runtime record to a fake config entry on a mocked ``hass``.

    Returns the mutable runtime dictionary so a test can assert on the values
    the integration wrote.
    """
    runtime_data = dict(values or {})
    entry = SimpleNamespace(
        entry_id=f"entry_{email}",
        data={"email": email},
        options={},
        unique_id=email,
        state=ConfigEntryState.LOADED,
        runtime_data=runtime_data,
    )
    # Services resolve the owning entry from the runtime record.
    runtime_data.setdefault("config_entry", entry)
    entries = list(getattr(hass, "_runtime_test_entries", []))
    entries = [other for other in entries if other.data.get("email") != email]
    entries.append(entry)
    hass._runtime_test_entries = entries
    hass.config_entries.async_entries.return_value = entries
    return entry.runtime_data


def remove_account(hass, email: str) -> None:
    """Drop the fake runtime record for ``email``."""
    entries = [
        entry
        for entry in getattr(hass, "_runtime_test_entries", [])
        if entry.data.get("email") != email
    ]
    hass._runtime_test_entries = entries
    hass.config_entries.async_entries.return_value = entries
