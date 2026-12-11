"""Bluetooth source helpers shared by the switch and select platforms."""

from __future__ import annotations

LOCAL_SPEAKER = "Local Speaker"
BLUETOOTH_A2DP_SOURCE = "A2DP-SOURCE"


def paired_bluetooth_devices(client) -> list[dict]:
    """Return the paired Bluetooth devices reported for an Echo."""
    state = getattr(client, "_bluetooth_state", None) or {}
    devices = state.get("pairedDeviceList") or []
    return [device for device in devices if isinstance(device, dict)]


def bluetooth_sources(client) -> list[dict]:
    """Return the paired devices that can be used as an audio source."""
    return [
        device
        for device in paired_bluetooth_devices(client)
        if device.get("friendlyName")
        and device.get("address")
        and BLUETOOTH_A2DP_SOURCE in (device.get("profiles") or [])
    ]


def bluetooth_source_names(client) -> list[str]:
    """Return the friendly names of the usable Bluetooth sources."""
    return [
        str(device["friendlyName"])
        for device in bluetooth_sources(client)
        if device.get("friendlyName")
    ]


def bluetooth_connected(client) -> bool:
    """Return whether a usable Bluetooth source is connected."""
    return any(device.get("connected") is True for device in bluetooth_sources(client))


def bluetooth_connected_name(client) -> str | None:
    """Return the friendly name of the connected Bluetooth source."""
    for device in bluetooth_sources(client):
        if device.get("connected") is True:
            return str(device["friendlyName"])
    return None


def bluetooth_current_source(client) -> str | None:
    """Return the source the player currently reports as selected."""
    names = bluetooth_source_names(client)
    source = getattr(client, "_source", None)
    if source in names:
        return source
    if source == LOCAL_SPEAKER:
        return None
    return bluetooth_connected_name(client)


def bluetooth_target_source(client) -> str | None:
    """Choose the source the Bluetooth switch should connect to.

    The last selected source wins. Otherwise the current source is reused,
    and with several paired devices the first one is chosen so the select can
    then offer the complete list to the user.
    """
    names = bluetooth_source_names(client)
    if not names:
        return None
    for attribute in ("_last_bluetooth_source", "_source"):
        source = getattr(client, attribute, None)
        if source in names:
            return source
    return names[0]
