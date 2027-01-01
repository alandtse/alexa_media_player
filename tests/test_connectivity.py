"""Regression tests for passive, account-owned Echo connectivity."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import EntityCategory
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.binary_sensor import (
    EchoConnectivitySensor,
    _is_echo,
    async_setup_platform,
    async_unload_entry,
)
from custom_components.alexa_media.connectivity import (
    EchoConnectivityState,
    connectivity_state,
)
from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.coordinator import AlexaMediaCoordinator
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.media_player import AlexaClient


def account():
    """An account with no enabled media players."""
    return {
        "login_obj": SimpleNamespace(
            close_requested=False,
            session=SimpleNamespace(closed=False),
            status={"login_successful": True},
        ),
        "coordinator": MagicMock(last_update_success=True),
        "devices": {
            "media_player": {
                "A": {"deviceFamily": "ECHO", "accountName": "Kitchen Echo"}
            }
        },
        "entities": {"media_player": {}, "binary_sensor": []},
        "options": {},
    }


@pytest.mark.parametrize(
    "online, expected",
    [(True, True), (False, False), (None, None), ("true", None), (1, None)],
)
def test_inventory_boolean_only(online, expected):
    """Missing/malformed online is unknown, never inferred as offline."""
    state = EchoConnectivityState()
    state.inventory([{"serialNumber": "A", "online": online}], state.generation)
    assert state.values["A"] is expected


@pytest.mark.parametrize(
    "status, expected",
    [("ONLINE", True), ("OFFLINE", False), ("UNKNOWN", None), (None, None)],
)
def test_push_explicit_status_only(status, expected):
    """Accept connection status only, without inferring from unrelated fields."""
    state = EchoConnectivityState()
    state.inventory([{"serialNumber": "A"}], 0)
    state.push("A", {"dopplerConnectionState": status, "online": True})
    state.push("unknown", {"dopplerConnectionState": "ONLINE"})
    state.push("A", None)
    state.push("A", {"volumeSetting": 50})
    assert state.values == {"A": expected}


def test_inventory_race_and_recovery():
    """A push beats an in-flight inventory; later fresh inventory can recover."""
    state = EchoConnectivityState()
    state.inventory([{"serialNumber": "A", "online": True}], 0)
    request_generation = state.generation
    state.push("A", {"dopplerConnectionState": "OFFLINE"})
    state.inventory([{"serialNumber": "A", "online": True}], request_generation)
    assert state.values["A"] is False
    state.inventory([{"serialNumber": "A"}], state.generation)
    assert state.values["A"] is False
    state.inventory([{"serialNumber": "A", "online": True}], state.generation)
    assert state.values["A"] is True
    request_generation = state.generation
    state.invalidate()
    state.inventory([{"serialNumber": "A", "online": True}], request_generation)
    assert state.values["A"] is None
    assert not state.account_available
    state.inventory([{"serialNumber": "A", "online": False}], state.generation)
    assert state.values["A"] is False


def test_account_separation_and_identity():
    """Shared physical serials retain separate account states and entity IDs."""
    first, second = account(), account()
    second["second_account_index"] = 1
    a = EchoConnectivitySensor(first["coordinator"], first, "A", "one@example.com")
    b = EchoConnectivitySensor(second["coordinator"], second, "A", "two@example.com")
    connectivity_state(first).inventory([{"serialNumber": "A", "online": False}], 0)
    assert a.is_on is False and b.is_on is None
    assert a.available and b.available
    assert a.unique_id != b.unique_id
    assert a.device_info["identifiers"] == {(DOMAIN, "A")}
    assert b.device_info["identifiers"] == {(DOMAIN, "a_two_example_com")}
    assert a.entity_category is EntityCategory.DIAGNOSTIC
    assert a.entity_registry_enabled_default is False
    assert not a.should_poll


@pytest.mark.parametrize(
    "failure", ["login", "closed", "closing", "coordinator", "account"]
)
def test_account_failure_and_recovery(failure):
    """Offline stays available; account/session failure becomes unavailable."""
    data = account()
    sensor = EchoConnectivitySensor(data["coordinator"], data, "A", "one@example.com")
    state = connectivity_state(data)
    state.inventory([{"serialNumber": "A", "online": False}], 0)
    assert sensor.available and sensor.is_on is False
    if failure == "login":
        data["login_obj"].status["login_successful"] = False
    elif failure == "closed":
        data["login_obj"].session.closed = True
    elif failure == "closing":
        data["login_obj"].close_requested = True
    elif failure == "coordinator":
        data["coordinator"].last_update_success = False
    else:
        state.invalidate()
    assert not sensor.available
    state.invalidate()
    data["login_obj"] = account()["login_obj"]
    data["coordinator"].last_update_success = True
    state.account_available = True
    assert sensor.available and sensor.is_on is None
    state.push("A", {"dopplerConnectionState": "ONLINE"})
    assert sensor.available and sensor.is_on is True


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["ECHO", "ECHO_AUTO"])
async def test_discovery_disabled_player_cleanup_zero_requests(family):
    """Inventory discovery honors filtered devices without needing a player."""
    data = account()
    hass = MagicMock()
    data = install_account(hass, "one@example.com", data)
    data["devices"]["media_player"]["A"]["deviceFamily"] = family
    added = MagicMock()
    with (
        patch("custom_components.alexa_media.binary_sensor.async_get_state") as kids,
        patch(
            "custom_components.alexa_media.binary_sensor.add_devices",
            AsyncMock(return_value=True),
        ),
        patch("alexapy.AlexaAPI.get_devices", AsyncMock()) as request,
    ):
        await async_setup_platform(hass, {"email": "one@example.com"}, added)
        sensor = added.call_args.args[0][0]
        assert isinstance(sensor, EchoConnectivitySensor)
        assert not data["entities"]["binary_sensor"]
        assert sensor.device_info["name"] == "Kitchen Echo"
        state = connectivity_state(data)
        with patch(
            "custom_components.alexa_media.binary_sensor.EchoConnectivitySensor",
            wraps=EchoConnectivitySensor,
        ) as construct:
            state.notify()
            state.notify()
            construct.assert_not_called()
        added.assert_called_once()
        # A newly accepted device is discovered; an excluded device is absent
        # from AMP's filtered media_player inventory and cannot create an entity.
        data["devices"]["media_player"]["B"] = {"deviceFamily": "ECHO"}
        data["devices"]["media_player"]["group"] = {"deviceFamily": "WHA"}
        state.notify()
        assert added.call_count == 2
        assert not data["entities"]["binary_sensor"]
        sensor.async_remove = AsyncMock()
        kids.return_value.async_start.assert_not_called()
        data["coordinator"].async_add_listener.assert_not_called()
        data["coordinator"].async_request_refresh.assert_not_called()
        request.assert_not_awaited()
        for entity in data["entities"]["binary_sensor"]:
            entity.async_remove = AsyncMock()
        await async_unload_entry(
            hass, SimpleNamespace(data={"email": "one@example.com"})
        )
        sensor.async_remove.assert_not_awaited()
        assert not state._listeners


def test_coordinator_failure_invalidates_without_requests():
    """Failure clears observations even when all diagnostic sensors are disabled."""
    coordinator = object.__new__(AlexaMediaCoordinator)
    coordinator.echo_connectivity = EchoConnectivityState()
    coordinator.echo_connectivity.inventory([{"serialNumber": "A", "online": True}], 0)
    coordinator.last_update_success = False
    with patch(
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.async_update_listeners"
    ):
        coordinator.async_update_listeners()
    assert coordinator.echo_connectivity.values["A"] is None
    assert not coordinator.echo_connectivity.account_available


def test_cached_inventory_never_observes_or_overwrites():
    """Cached boot data creates unknowns and cannot undo push or recover failure."""
    state = EchoConnectivityState()
    inventory = [{"serialNumber": "A", "online": True}]
    state.inventory(inventory, state.generation, cached=True)
    assert state.values["A"] is None
    state.push("A", {"dopplerConnectionState": "OFFLINE"})
    state.inventory(inventory, state.generation, cached=True)
    assert state.values["A"] is False
    state.invalidate()
    state.inventory(inventory, state.generation, cached=True)
    assert state.values["A"] is None


@pytest.mark.asyncio
async def test_entity_listener_removed_on_unload():
    """Enabling/disabling a diagnostic only adds/removes a local callback."""
    data = account()
    sensor = EchoConnectivitySensor(data["coordinator"], data, "A", "one@example.com")
    callbacks = []
    sensor.async_on_remove = callbacks.append
    sensor.async_write_ha_state = MagicMock()
    await sensor.async_added_to_hass()
    assert data["entities"]["binary_sensor"] == [sensor]
    state = connectivity_state(data)
    state.inventory([{"serialNumber": "A", "online": True}], 0)
    sensor.async_write_ha_state.assert_called_once()
    for callback in callbacks:
        callback()
    assert not data["entities"]["binary_sensor"]
    state.push("A", {"dopplerConnectionState": "OFFLINE"})
    sensor.async_write_ha_state.assert_called_once()
    await sensor.async_added_to_hass()
    assert data["entities"]["binary_sensor"] == [sensor]
    data["coordinator"].async_add_listener.assert_not_called()
    data["coordinator"].async_request_refresh.assert_not_called()


def test_alexapy_no_data_fallback_is_not_fresh():
    """AlexaPy's identity-preserving fallback must not undo an explicit push."""
    state = EchoConnectivityState()
    devices = [{"serialNumber": "A", "online": True}]
    state.inventory(devices, 0, previous_inventory=devices)
    assert state.values["A"] is None
    state.push("A", {"dopplerConnectionState": "OFFLINE"})
    state.inventory(devices, state.generation, previous_inventory=devices)
    assert state.values["A"] is False
    # A successful JSON response produces a distinct list, even if equal.
    state.inventory([dict(devices[0])], state.generation, previous_inventory=devices)
    assert state.values["A"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_account_unload_removes_discovery_before_platform_reset(registered):
    """Forwarded platform unload cannot leave account discovery subscribed."""
    from custom_components.alexa_media import async_unload_entry as unload_account

    data = account()
    state = connectivity_state(data)
    listener = MagicMock()
    if registered:
        data["connectivity_discovery_unsub"] = state.add_listener(listener)
    hass = MagicMock()
    data = install_account(hass, "one@example.com", data)

    async def unload_platform(entry, component):
        # Forwarded unload resets the platform without calling its unload hook.
        assert "connectivity_discovery_unsub" not in data
        assert not state._listeners
        data["entities"][component] = []
        state.notify()
        return True

    hass.config_entries.async_forward_entry_unload = AsyncMock(
        side_effect=unload_platform
    )
    with (
        patch("custom_components.alexa_media.close_connections", AsyncMock()),
        patch("custom_components.alexa_media.notify_async_unload_entry", AsyncMock()),
    ):
        assert await unload_account(
            hass,
            SimpleNamespace(data={"email": "one@example.com", "url": "amazon.com"}),
        )
    hass.config_entries.async_forward_entry_unload.assert_awaited()
    listener.assert_not_called()


@pytest.mark.parametrize(
    "family",
    [
        "ECHO",
        "ECHO_SHOW",
        "ECHO_SPOT",
        "ECHO_AUTO",
        "ROOK",
        "KNIGHT",
        "REAVER",
        "MANTIS",
    ],
)
def test_echo_families(family):
    """Connectivity eligibility is independent of Amazon Kids support."""
    assert _is_echo({"deviceFamily": family})


@pytest.mark.parametrize(
    "family", ["WHA", "FIRE_TV", "TABLET", "SONOS", "ECHOLOCATION", "UNKNOWN", None, 1]
)
def test_non_echo_families(family):
    """An online field alone does not identify a physical Echo."""
    assert not _is_echo({"deviceFamily": family, "online": True})


@pytest.mark.asyncio
async def test_unload_removes_all_added_connectivity_sensors():
    """Removal callbacks may shrink the tracking list during unload."""
    data = account()
    data["devices"]["media_player"]["B"] = {"deviceFamily": "ECHO"}
    hass = MagicMock()
    data = install_account(hass, "one@example.com", data)
    sensors = []
    for serial in ("A", "B"):
        sensor = EchoConnectivitySensor(
            data["coordinator"], data, serial, "one@example.com"
        )
        callbacks = []
        sensor.async_on_remove = callbacks.append
        await sensor.async_added_to_hass()

        async def remove(callbacks=callbacks):
            for callback in callbacks:
                callback()

        sensor.async_remove = AsyncMock(side_effect=remove)
        sensors.append(sensor)
    await async_unload_entry(hass, SimpleNamespace(data={"email": "one@example.com"}))
    for sensor in sensors:
        sensor.async_remove.assert_awaited_once()
    assert not data["entities"]["binary_sensor"]
    assert not connectivity_state(data)._listeners


@pytest.mark.parametrize("success", [False, True])
def test_refresh_completion_preserves_failure_invalidation(success):
    """Every completed failed refresh invalidates without listener notification."""
    coordinator = object.__new__(AlexaMediaCoordinator)
    state = coordinator.echo_connectivity = EchoConnectivityState()
    state.inventory([{"serialNumber": "A", "online": True}], 0)
    coordinator.last_update_success = success
    with patch(
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator._async_refresh_finished"
    ):
        coordinator._async_refresh_finished()
    assert state.values["A"] is (True if success else None)
    assert state.account_available is success


def _player_payload(online):
    """Return a stored Echo payload with the given inventory value."""
    return {
        "serialNumber": "A",
        "accountName": "Kitchen Echo",
        "deviceFamily": "ECHO",
        "deviceType": "A3RMGO6LYLH7YN",
        "appDeviceList": [],
        "deviceOwnerCustomerId": "CUSTOMER",
        "softwareVersion": "1",
        "online": online,
        "capabilities": [],
        "clusterMembers": [],
        "parentClusters": [],
        "auth_info": {
            "authenticated": True,
            "canAccessPrimeMusicContent": False,
            "customerEmail": "test@example.com",
            "customerId": "CUSTOMER",
            "customerName": "Test",
        },
    }


def _player(hass, runtime):
    """Create a media player owned by the account, with no network."""
    login = MagicMock(email="test@example.com", url="amazon.com")
    runtime["login_obj"] = login
    install_account(hass, "test@example.com", runtime)
    client = AlexaClient(None, login)
    client.hass = hass
    client.alexa_api = MagicMock()
    return client, connectivity_state(get_account(hass, "test@example.com"))


@pytest.mark.parametrize(
    ("stored", "status", "expected"),
    [(True, "OFFLINE", False), (False, "ONLINE", True)],
)
async def test_refresh_keeps_pushed_connection_over_stored_payload(
    stored, status, expected
):
    """A stored payload must not undo a newer connection push."""
    client, state = _player(MagicMock(), account())
    payload = _player_payload(stored)
    state.inventory([payload], state.generation)
    await client.refresh(payload, skip_api=True)
    assert client.available is stored

    state.push("A", {"dopplerConnectionState": status})
    await client.refresh(payload, skip_api=True)
    assert client.available is expected

    # A newer inventory is authoritative again.
    state.inventory([payload], state.generation)
    await client.refresh(payload, skip_api=True)
    assert client.available is stored


@pytest.mark.parametrize("online", [True, False])
@pytest.mark.parametrize("known", [True, False])
async def test_refresh_uses_payload_without_observation(online, known):
    """Without an observation the payload decides, also after an account failure."""
    client, state = _player(MagicMock(), account())
    payload = _player_payload(online)
    if known:
        state.inventory([_player_payload(not online)], state.generation)
        state.invalidate()
    await client.refresh(payload, skip_api=True)
    assert client.available is online


async def test_refresh_before_registration_uses_payload():
    """A client without hass, as during its first initialization, still works."""
    client = AlexaClient(None, MagicMock(email="test@example.com", url="amazon.com"))
    client.alexa_api = MagicMock()
    await client.refresh(_player_payload(False), skip_api=True)
    assert client.available is False
