"""Tests for the Bluetooth switch, select and media player source memory."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import (
    select as select_platform,
    switch as switch_platform,
)
from custom_components.alexa_media.bluetooth import (
    bluetooth_connected,
    bluetooth_connected_name,
    bluetooth_source_names,
    bluetooth_target_source,
)
from custom_components.alexa_media.media_player import AlexaClient
from custom_components.alexa_media.select import BluetoothSourceSelect
from custom_components.alexa_media.switch import BluetoothSwitch

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"


def _login():
    """Return a login object good enough for AlexaAPI construction."""
    login = MagicMock()
    login.email = EMAIL
    login.url = "amazon.com"
    login.session = MagicMock()
    login._headers = {}
    login._get_cookies_from_session.return_value = {
        "csrf": SimpleNamespace(value="csrf")
    }
    return login


LOGIN = _login()


def _device(name, address="AA:BB:CC:DD:EE:FF", connected=False, profiles=None):
    """Return one paired Bluetooth device."""
    return {
        "friendlyName": name,
        "address": address,
        "connected": connected,
        "profiles": profiles if profiles is not None else ["A2DP-SOURCE"],
    }


def _client(
    paired=None,
    *,
    source="Local Speaker",
    last_source=None,
    available=True,
    assumed_state=False,
):
    """Return a media player client with Bluetooth state."""
    client = SimpleNamespace(
        unique_id=SERIAL,
        device_serial_number=SERIAL,
        device_name="Kitchen Echo",
        available=available,
        assumed_state=assumed_state,
        _login=LOGIN,
        _source=source,
        _source_list=["Local Speaker", "Phone", "Tablet"],
        _connected_bluetooth=None,
        _last_bluetooth_source=last_source,
        _bluetooth_state={"pairedDeviceList": paired or []},
        schedule_update_ha_state=MagicMock(),
    )

    async def _select(selected):
        client._source = selected
        client._connected_bluetooth = None if selected == "Local Speaker" else selected

    client.async_select_source = AsyncMock(side_effect=_select)
    return client


def _entity(client):
    """Create the Bluetooth switch and give it a mock HA runtime."""
    entity = BluetoothSwitch(client)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.schedule_update_ha_state = MagicMock()
    return entity


@pytest.fixture
def account():
    """Return an empty account record."""
    return {
        "login_obj": LOGIN,
        "devices": {"media_player": {}, "switch": {}, "smart_switch": []},
        "entities": {
            "media_player": {},
            "switch": {},
            "select": [],
            "smart_switch": [],
            "amazon_kids_switch": [],
        },
        "options": {},
    }


@pytest.fixture
def mock_hass(account):
    """Return a mocked hass with the account installed."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    install_account(hass, EMAIL, account)
    return hass


def _add_echo(account, capabilities=("PAIR_BT_SOURCE",), **client_kwargs):
    """Add one Echo and its client to the account."""
    client = _client(**client_kwargs)
    account["devices"]["media_player"][SERIAL] = {
        "capabilities": list(capabilities),
        "deviceFamily": "OTHER",
    }
    account["entities"]["media_player"][SERIAL] = client
    return client


async def _setup(mock_hass):
    """Run switch setup and return the add_devices mock."""
    with patch.object(
        switch_platform, "add_devices", new_callable=AsyncMock, return_value=True
    ) as add_devices:
        assert await switch_platform.async_setup_platform(
            mock_hass, {"email": EMAIL}, MagicMock()
        )
    return add_devices


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_only_a2dp_sources_with_address_are_usable():
    """A paired device needs A2DP-SOURCE and an address to be controllable."""
    client = _client(
        [
            _device("Phone"),
            _device("NoAddress", address=""),
            _device("Headset", profiles=["HFP"]),
        ]
    )
    assert bluetooth_source_names(client) == ["Phone"]
    assert bluetooth_connected(client) is False
    assert bluetooth_connected_name(client) is None


def test_target_prefers_last_then_source_then_first():
    """The target is the last source, the current source, or the first one."""
    assert bluetooth_target_source(_client([_device("Phone")])) == "Phone"
    assert (
        bluetooth_target_source(
            _client([_device("Phone"), _device("Tablet")], source="Tablet")
        )
        == "Tablet"
    )
    assert (
        bluetooth_target_source(
            _client(
                [_device("Phone"), _device("Tablet")],
                source="Local Speaker",
                last_source="Phone",
            )
        )
        == "Phone"
    )
    assert (
        bluetooth_target_source(
            _client([_device("Phone"), _device("Tablet")], source="Local Speaker")
        )
        == "Phone"
    )
    assert bluetooth_target_source(_client([])) is None


def test_target_ignores_a_last_source_that_is_no_longer_paired():
    """A stale remembered device does not get selected."""
    client = _client(
        [_device("Phone"), _device("Tablet")],
        source="Local Speaker",
        last_source="Old phone",
    )
    assert bluetooth_target_source(client) == "Phone"


# ---------------------------------------------------------------------------
# Entity state
# ---------------------------------------------------------------------------


def test_state_uses_current_source_and_connected_fallback():
    """The source gives immediate feedback; the paired list is the fallback."""
    client = _client([_device("Phone", connected=True)], source=None)
    entity = _entity(client)
    assert entity.is_on is True

    client._source = "Phone"
    assert entity.is_on is True

    client._source = "Local Speaker"
    assert entity.is_on is False

    client._source = None
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone")]}
    assert entity.is_on is False


def test_state_ignores_a_connected_device_that_is_not_an_audio_source():
    """A connected headset without A2DP-SOURCE is not the switch's state."""
    client = _client([_device("Headset", connected=True, profiles=["HFP"])])
    entity = _entity(client)
    assert entity.is_on is False


def test_available_requires_the_echo_and_a_known_bluetooth_state():
    """Availability follows the client and the presence of Bluetooth data."""
    client = _client([])
    entity = _entity(client)
    assert entity.available is True

    client.available = False
    assert entity.available is False

    client.available = True
    client._bluetooth_state = None
    assert entity.available is False


def test_attributes_and_icon_describe_the_current_connection():
    """The switch exposes the connected, paired and remembered devices."""
    client = _client(
        [_device("Phone", connected=True), _device("Tablet")],
        source="Phone",
        last_source="Phone",
    )
    entity = _entity(client)
    assert entity.extra_state_attributes == {
        "connected_device": "Phone",
        "paired_devices": ["Phone", "Tablet"],
        "last_device": "Phone",
    }
    assert entity.icon == "mdi:bluetooth"

    client._source = "Local Speaker"
    assert entity.icon == "mdi:bluetooth-off"

    client._last_bluetooth_source = None
    assert entity.extra_state_attributes["last_device"] is None


def test_assumed_state_follows_the_media_player():
    """The switch inherits the media player's assumed state."""
    entity = _entity(_client([]))
    assert entity.assumed_state is False
    entity._client.assumed_state = True
    assert entity.assumed_state is True


# ---------------------------------------------------------------------------
# Turning on/off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_on_uses_the_last_source():
    """A remembered source is used when several devices are paired."""
    client = _client(
        [_device("Phone"), _device("Tablet")],
        source="Local Speaker",
        last_source="Tablet",
    )
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Tablet")
    assert client._source == "Tablet"
    assert entity.is_on is True
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_turn_on_uses_the_only_source():
    """A single paired device needs no previous selection."""
    client = _client([_device("Phone")])
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Phone")
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_turn_on_does_nothing_when_already_connected():
    """An already connected source is not connected again."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_without_paired_source_raises():
    """There is nothing to connect to."""
    client = _client([])
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="No paired Bluetooth"):
        await entity.async_turn_on()

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_with_several_sources_uses_the_first():
    """With no remembered source the first paired device gets connected."""
    client = _client([_device("Phone"), _device("Tablet")])
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Phone")
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_turn_on_falls_back_to_single_source_after_stale_last_source():
    """A stale remembered device does not block the only valid source."""
    client = _client([_device("Phone")], last_source="Old phone")
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Phone")


@pytest.mark.asyncio
async def test_turn_off_disconnects_and_returns_to_the_local_speaker():
    """Turning off calls the media player source selection with Local Speaker."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_select_source.assert_awaited_once_with("Local Speaker")
    assert client._source == "Local Speaker"
    assert entity.is_on is False
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_turn_off_is_a_noop_when_already_local():
    """An already disconnected Echo is not asked again."""
    client = _client([])
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_off_still_disconnects_when_state_is_unknown():
    """A stale connected source is cleaned up even if is_on is unknown."""
    client = _client([])
    client._source = None
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_select_source.assert_awaited_once_with("Local Speaker")


# ---------------------------------------------------------------------------
# Setup and events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_creates_bluetooth_switch_for_capable_echo(mock_hass, account):
    """An Echo advertising PAIR_BT_SOURCE gets the switch."""
    _add_echo(account)

    add_devices = await _setup(mock_hass)

    added = add_devices.call_args.args[1]
    assert [entity.unique_id for entity in added] == [f"{SERIAL}_bluetooth"]
    assert added[0].translation_key == "bluetooth"


@pytest.mark.asyncio
async def test_setup_skips_echo_without_bluetooth_capability(mock_hass, account):
    """An Echo without PAIR_BT_SOURCE gets no Bluetooth switch."""
    _add_echo(account, capabilities=("MUSIC_SKILL",))

    add_devices = await _setup(mock_hass)

    added = add_devices.call_args.args[1]
    assert not [entity for entity in added if entity.unique_id.endswith("_bluetooth")]


@pytest.mark.asyncio
async def test_setup_does_not_duplicate_the_switch(mock_hass, account):
    """An already registered Bluetooth switch is left alone."""
    _add_echo(account)
    account["entities"]["switch"][SERIAL] = {"bluetooth": object()}

    add_devices = await _setup(mock_hass)

    assert add_devices.call_args.args[1] == []


@pytest.mark.asyncio
async def test_added_to_hass_subscribes_and_removes_the_listener():
    """The entity subscribes to account events and cleans up on removal."""
    entity = _entity(_client([]))
    unsub = MagicMock()
    with (
        patch.object(
            switch_platform,
            "async_dispatcher_connect",
            return_value=unsub,
        ) as connect,
        patch.object(
            switch_platform.SwitchDevice,
            "async_added_to_hass",
            new_callable=AsyncMock,
        ),
    ):
        await entity.async_added_to_hass()

    connect.assert_called_once()
    assert connect.call_args.args[0] is entity.hass
    unsub.assert_not_called()

    entity._call_on_remove_callbacks()
    unsub.assert_called_once()


def test_event_schedules_a_state_write():
    """Any account event republishes the switch after the client changed."""
    entity = _entity(_client([]))
    entity.schedule_update_ha_state.reset_mock()

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})

    entity.schedule_update_ha_state.assert_called_once()


def test_event_before_an_entity_id_is_assigned_is_harmless():
    """A push that arrives during startup does not raise."""
    entity = _entity(_client([]))
    entity.schedule_update_ha_state.side_effect = switch_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


@pytest.mark.asyncio
async def test_async_update_ignores_an_entity_not_added_yet():
    """A refresh before Home Assistant assigns an entity id is harmless."""
    entity = _entity(_client([]))
    entity.schedule_update_ha_state.side_effect = switch_platform.NoEntitySpecifiedError

    await entity.async_update()


@pytest.mark.asyncio
async def test_async_update_schedules_a_state_write():
    """The normal update path republishes the client state."""
    entity = _entity(_client([]))
    entity.schedule_update_ha_state.reset_mock()

    await entity.async_update()

    entity.schedule_update_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# Media player source memory
# ---------------------------------------------------------------------------


def _real_client(paired):
    """Create an AlexaClient with no hass, so API calls are awaited directly."""
    client = AlexaClient(None, LOGIN)
    client.hass = None
    client._bluetooth_state = {"pairedDeviceList": paired}
    client._source = "Local Speaker"
    client._source_list = ["Local Speaker", "Phone", "Tablet"]
    client._connected_bluetooth = None
    client._last_bluetooth_source = None
    client.async_update = AsyncMock()
    client.alexa_api.set_bluetooth = AsyncMock()
    client.alexa_api.disconnect_bluetooth = AsyncMock()
    client.schedule_update_ha_state = MagicMock()
    return client


@pytest.mark.asyncio
async def test_select_source_remembers_the_last_bluetooth_source():
    """Selecting a Bluetooth source records it for the switch to reuse."""
    client = _real_client([_device("Phone"), _device("Tablet")])

    await client.async_select_source("Tablet")

    client.alexa_api.set_bluetooth.assert_awaited_once_with("AA:BB:CC:DD:EE:FF")
    assert client._source == "Tablet"
    assert client._connected_bluetooth == "Tablet"
    assert client._last_bluetooth_source == "Tablet"


@pytest.mark.asyncio
async def test_select_source_local_keeps_the_last_bluetooth_source():
    """Disconnecting does not forget which device to reconnect to."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    client._last_bluetooth_source = "Phone"

    await client.async_select_source("Local Speaker")

    client.alexa_api.disconnect_bluetooth.assert_awaited_once()
    assert client._source == "Local Speaker"
    assert client._connected_bluetooth is None
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_select_unknown_source_changes_nothing():
    """An unknown source is ignored without touching the remembered device."""
    client = _real_client([_device("Phone")])
    client._last_bluetooth_source = "Phone"

    await client.async_select_source("Missing")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_select_source_without_address_changes_nothing():
    """A paired entry without an address cannot be connected."""
    client = _real_client([_device("NoAddress", address="")])
    client._last_bluetooth_source = "Phone"

    await client.async_select_source("NoAddress")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_select_source_without_bluetooth_state_does_not_crash():
    """A client that has not refreshed Bluetooth data is safe to select on."""
    client = _real_client([])
    client._bluetooth_state = None

    await client.async_select_source("Phone")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"


def test_source_helpers_expose_only_a2dp_devices():
    """The media player source helpers keep the existing Bluetooth filtering."""
    client = _real_client(
        [
            _device("Phone", connected=True),
            _device("Tablet"),
            _device("Headset", profiles=["HFP"]),
        ]
    )

    assert client._get_source() == "Phone"
    assert client._get_source_list() == ["Local Speaker", "Phone", "Tablet"]
    assert client._get_connected_bluetooth() == "Phone"

    client._bluetooth_state = {"pairedDeviceList": [_device("Tablet")]}
    assert client._get_source() == "Local Speaker"
    assert client._get_connected_bluetooth() is None


@pytest.mark.asyncio
async def test_select_source_with_hass_schedules_the_api_task():
    """Home Assistant owns the API task when the client has a hass."""
    client = _real_client([_device("Phone")])
    client.hass = MagicMock()
    client.hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())

    await client.async_select_source("Phone")

    client.hass.async_create_task.assert_called_once()
    assert client._source == "Phone"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_with_hass_schedules_the_api_task():
    """Disconnecting is also scheduled through hass when available."""
    client = _real_client([_device("Phone", connected=True)])
    client.hass = MagicMock()
    client.hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())

    await client.async_select_source("Local Speaker")

    client.hass.async_create_task.assert_called_once()
    assert client._source == "Local Speaker"


# ---------------------------------------------------------------------------
# Bluetooth source select
# ---------------------------------------------------------------------------


def _select_entity(client):
    """Create the Bluetooth select and give it a mock HA runtime."""
    entity = BluetoothSourceSelect(client)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.schedule_update_ha_state = MagicMock()
    return entity


async def _select_setup(mock_hass):
    """Run select setup and return the add_devices mock."""
    with patch.object(
        select_platform, "add_devices", new_callable=AsyncMock, return_value=True
    ) as add_devices:
        assert await select_platform.async_setup_platform(
            mock_hass, {"email": EMAIL}, MagicMock()
        )
    return add_devices


@pytest.mark.asyncio
async def test_select_setup_creates_it_for_capable_echo(mock_hass, account):
    """An Echo advertising PAIR_BT_SOURCE gets the source select."""
    _add_echo(account)

    add_devices = await _select_setup(mock_hass)

    added = add_devices.call_args.args[1]
    assert [entity.unique_id for entity in added] == [f"{SERIAL}_bluetooth_source"]
    assert added[0].translation_key == "bluetooth_source"


@pytest.mark.asyncio
async def test_select_setup_skips_echo_without_bluetooth(mock_hass, account):
    """An Echo without PAIR_BT_SOURCE gets no Bluetooth select."""
    _add_echo(account, capabilities=("MUSIC_SKILL",))

    await _select_setup(mock_hass)

    assert account["entities"]["select"] == []


@pytest.mark.asyncio
async def test_select_setup_does_not_duplicate(mock_hass, account):
    """An already registered Bluetooth select is left alone."""
    _add_echo(account)
    existing = SimpleNamespace(unique_id=f"{SERIAL}_bluetooth_source")
    account["entities"]["select"] = [existing]

    await _select_setup(mock_hass)

    assert account["entities"]["select"] == [existing]


def test_select_options_and_current_source_follow_the_player():
    """The options are the paired devices and the value is the player source."""
    client = _client(
        [
            _device("Phone", connected=True),
            _device("Tablet"),
            _device("Headset", profiles=["HFP"]),
        ],
        source="Phone",
    )
    entity = _select_entity(client)
    assert entity.options == ["Phone", "Tablet"]
    assert entity.current_option == "Phone"

    client._source = "Tablet"
    assert entity.current_option == "Tablet"

    client._source = "Local Speaker"
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone")]}
    assert entity.current_option is None

    client._source = None
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone", connected=True)]}
    assert entity.current_option == "Phone"


def test_select_available_only_while_bluetooth_is_on():
    """The list is offered only when Bluetooth is connected."""
    client = _client([_device("Phone")], source="Local Speaker")
    entity = _select_entity(client)
    assert entity.available is False

    client._source = "Phone"
    assert entity.available is True

    client._source = "Local Speaker"
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone", connected=True)]}
    assert entity.available is True

    client.available = False
    assert entity.available is False


def test_select_attributes_and_assumed_state():
    """The select exposes the connected/paired list and the player assumption."""
    client = _client(
        [_device("Phone", connected=True), _device("Tablet")], source="Phone"
    )
    entity = _select_entity(client)
    assert entity.extra_state_attributes == {
        "connected_device": "Phone",
        "paired_devices": ["Phone", "Tablet"],
    }
    assert entity.assumed_state is False
    client.assumed_state = True
    assert entity.assumed_state is True


@pytest.mark.asyncio
async def test_select_option_connects_and_updates_the_player():
    """Selecting a device goes through the media player source selection."""
    client = _client(
        [_device("Phone", connected=True), _device("Tablet")], source="Phone"
    )
    entity = _select_entity(client)

    await entity.async_select_option("Tablet")

    client.async_select_source.assert_awaited_once_with("Tablet")
    assert client._source == "Tablet"
    assert entity.current_option == "Tablet"
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_select_unknown_option_raises():
    """An option that is no longer paired is rejected."""
    client = _client([_device("Phone")], source="Phone")
    entity = _select_entity(client)

    with pytest.raises(HomeAssistantError, match="Unknown Bluetooth source"):
        await entity.async_select_option("Missing")

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_select_added_to_hass_subscribes_and_cleans_up():
    """The select follows account events and removes its listener."""
    entity = _select_entity(_client([]))
    unsub = MagicMock()
    with (
        patch.object(
            select_platform,
            "async_dispatcher_connect",
            return_value=unsub,
        ) as connect,
        patch.object(
            select_platform.SelectEntity,
            "async_added_to_hass",
            new_callable=AsyncMock,
        ),
    ):
        await entity.async_added_to_hass()

    connect.assert_called_once()
    assert connect.call_args.args[0] is entity.hass
    unsub.assert_not_called()
    entity._call_on_remove_callbacks()
    unsub.assert_called_once()


def test_select_event_before_an_entity_id_is_assigned_is_harmless():
    """A push that arrives during startup does not raise."""
    entity = _select_entity(_client([]))
    entity.schedule_update_ha_state.side_effect = select_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


@pytest.mark.asyncio
async def test_select_update_before_an_entity_id_is_assigned_is_harmless():
    """A poll during startup does not raise."""
    entity = _select_entity(_client([]))
    entity.schedule_update_ha_state.side_effect = select_platform.NoEntitySpecifiedError

    await entity.async_update()


@pytest.mark.asyncio
async def test_select_event_and_update_publish_state():
    """Events and polling republish the source without another API read."""
    entity = _select_entity(_client([]))
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})
    entity.schedule_update_ha_state.assert_called_once()

    entity.schedule_update_ha_state.reset_mock()
    await entity.async_update()
    entity.schedule_update_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# Metadata, setup retry and unload
# ---------------------------------------------------------------------------


def test_entities_are_normal_controls_on_the_echo_device():
    """Both entities use the Echo identity and stay out of Configuration."""
    client = _client([_device("Phone")])
    switch = _entity(client)
    select = _select_entity(client)

    for entity, unique_suffix, translation_key in (
        (switch, "_bluetooth", "bluetooth"),
        (select, "_bluetooth_source", "bluetooth_source"),
    ):
        assert entity.unique_id == f"{SERIAL}{unique_suffix}"
        assert entity.translation_key == translation_key
        assert entity.has_entity_name is True
        assert entity.entity_category is None
        assert entity.device_info == {
            "identifiers": {("alexa_media", SERIAL)},
        }


@pytest.mark.asyncio
async def test_select_setup_add_failure_does_not_track_the_select(mock_hass, account):
    """A rejected batch leaves the runtime list untouched for a later retry."""
    _add_echo(account)
    with patch.object(
        select_platform, "add_devices", new_callable=AsyncMock, return_value=False
    ):
        assert (
            await select_platform.async_setup_platform(
                mock_hass, {"email": EMAIL}, MagicMock()
            )
            is False
        )

    assert account["entities"]["select"] == []


@pytest.mark.asyncio
async def test_select_unload_removes_the_select(mock_hass, account):
    """Unload removes the Bluetooth select with the other selects."""
    select = MagicMock()
    select.async_remove = AsyncMock()
    account["entities"]["select"] = [select]
    entry = MagicMock()
    entry.data = {"email": EMAIL}
    entry.runtime_data = None

    assert await select_platform.async_unload_entry(mock_hass, entry)
    select.async_remove.assert_awaited_once()
