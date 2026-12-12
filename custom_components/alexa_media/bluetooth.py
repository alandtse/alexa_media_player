"""Bluetooth source helpers shared by the switch and select platforms."""

from __future__ import annotations

LOCAL_SPEAKER = "Local Speaker"
BLUETOOTH_A2DP_SOURCE = "A2DP-SOURCE"


def is_valid_bluetooth_state(state) -> bool:
    """Return whether a readback has the shape the players rely on."""
    if not isinstance(state, dict):
        return False
    devices = state.get("pairedDeviceList")
    if not isinstance(devices, list):
        return False
    for device in devices:
        if not isinstance(device, dict):
            return False
        if not isinstance(device.get("friendlyName"), str):
            return False
        if not isinstance(device.get("connected"), bool):
            return False
        if "profiles" not in device or (
            device["profiles"] is not None and not isinstance(device["profiles"], list)
        ):
            return False
    return True


def paired_bluetooth_devices(client) -> list[dict]:
    """Return the paired Bluetooth devices reported for an Echo."""
    state = getattr(client, "_bluetooth_state", None) or {}
    devices = state.get("pairedDeviceList")
    if not isinstance(devices, list):
        return []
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


def bluetooth_option_devices(client) -> dict[str, dict]:
    """Map unique display labels to paired sources.

    A peer may legitimately be named "Local Speaker", which is also the
    media player's disconnect value. The address suffix keeps that peer
    selectable without colliding with the disconnect action. Duplicate
    friendly names get the same treatment.
    """
    options: dict[str, dict] = {}
    for device in bluetooth_sources(client):
        name = str(device["friendlyName"])
        label = name
        if label == LOCAL_SPEAKER or label in options:
            address = str(device.get("address") or "")
            suffix = address[-5:] if address else str(len(options) + 1)
            label = f"{name} ({suffix})"
            counter = 2
            while label in options:
                label = f"{name} ({suffix}-{counter})"
                counter += 1
        options[label] = device
    return options


def bluetooth_option_for_source(
    client, source: str | None, address: str | None = None
) -> str | None:
    """Return the display label for a connected source.

    The address disambiguates peers that share a friendly name.
    """
    if not source:
        return None
    for label, device in bluetooth_option_devices(client).items():
        if device.get("friendlyName") != source:
            continue
        if address is None or device.get("address") == address:
            return label
    return None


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
    if source in names and (
        source != LOCAL_SPEAKER
        or bluetooth_connected_name(client) == LOCAL_SPEAKER
        or getattr(client, "_connected_bluetooth", None) == LOCAL_SPEAKER
    ):
        return source
    remembered = getattr(client, "_connected_bluetooth", None)
    if remembered in names:
        return remembered
    return bluetooth_connected_name(client)


def bluetooth_current_address(client) -> str | None:
    """Return the address of the current usable Bluetooth source."""
    sources = bluetooth_sources(client)
    source = bluetooth_current_source(client)
    if source:
        address = getattr(client, "_connected_bluetooth_address", None)
        if address:
            for device in sources:
                if (
                    device.get("address") == address
                    and device.get("friendlyName") == source
                ):
                    return str(address)
        matches = [device for device in sources if device.get("friendlyName") == source]
        if len(matches) == 1:
            address = matches[0].get("address")
            return str(address) if address else None
    for device in sources:
        if device.get("connected") is True:
            address = device.get("address")
            return str(address) if address else None
    return None


def bluetooth_is_on(client) -> bool:
    """Return whether a usable Bluetooth audio source is selected."""
    names = bluetooth_source_names(client)
    source = getattr(client, "_source", None)
    remembered = getattr(client, "_connected_bluetooth", None)
    if (
        source == LOCAL_SPEAKER
        and remembered not in names
        and bluetooth_connected_name(client) is None
    ):
        return False
    return bluetooth_current_source(client) is not None


def bluetooth_target_device(client) -> dict | None:
    """Choose the paired source the Bluetooth switch should connect to.

    The last selected source wins. Otherwise the current source is reused,
    and with several paired devices the first one is chosen so the select can
    then offer the complete list to the user.
    """
    sources = bluetooth_sources(client)
    if not sources:
        return None
    for attribute in ("_last_bluetooth_address", "_connected_bluetooth_address"):
        address = getattr(client, attribute, None)
        if address:
            for device in sources:
                if device.get("address") == address:
                    return device
    for attribute in ("_last_bluetooth_source", "_source"):
        source = getattr(client, attribute, None)
        for device in sources:
            if device.get("friendlyName") == source:
                return device
    return sources[0]


def bluetooth_target_source(client) -> str | None:
    """Return the friendly name of the source the switch should connect to."""
    device = bluetooth_target_device(client)
    return str(device["friendlyName"]) if device is not None else None
