"""Tests for the Bluetooth switch, select and media player source memory."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexapyLoginError
from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import (
    media_player as media_player_platform,
    select as select_platform,
    switch as switch_platform,
)
from custom_components.alexa_media.bluetooth import (
    bluetooth_connected,
    bluetooth_connected_name,
    bluetooth_current_address,
    bluetooth_current_source,
    bluetooth_is_on,
    bluetooth_option_devices,
    bluetooth_option_for_source,
    bluetooth_source_names,
    bluetooth_target_device,
    is_valid_bluetooth_state,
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
PHONE_ADDRESS = "AA:BB:CC:DD:EE:01"
TABLET_ADDRESS = "AA:BB:CC:DD:EE:02"
HEADSET_ADDRESS = "AA:BB:CC:DD:EE:03"


def _device(name, address=None, connected=False, profiles=None):
    """Return one paired Bluetooth device."""
    addresses = {
        "Phone": PHONE_ADDRESS,
        "Tablet": TABLET_ADDRESS,
        "Headset": HEADSET_ADDRESS,
    }
    return {
        "friendlyName": name,
        "address": address if address is not None else addresses.get(name, ""),
        "connected": connected,
        "profiles": profiles if profiles is not None else ["A2DP-SOURCE"],
    }


def _target_name(client):
    """Return the target source name for tests."""
    device = bluetooth_target_device(client)
    return str(device["friendlyName"]) if device is not None else None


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
        _connected_bluetooth_address=None,
        _last_bluetooth_source=last_source,
        _last_bluetooth_address=None,
        _bluetooth_state={"pairedDeviceList": paired or []},
        schedule_update_ha_state=MagicMock(),
    )

    async def _connect(address, selected=None):
        resolved = selected or next(
            (
                device["friendlyName"]
                for device in (client._bluetooth_state or {}).get(
                    "pairedDeviceList", []
                )
                if device.get("address") == address
            ),
            None,
        )
        if resolved:
            client._source = resolved
            client._connected_bluetooth = resolved
            client._connected_bluetooth_address = address
            client._last_bluetooth_source = resolved
            client._last_bluetooth_address = address
            client._bluetooth_state = {
                "pairedDeviceList": [
                    {**device, "connected": device.get("address") == address}
                    for device in (client._bluetooth_state or {}).get(
                        "pairedDeviceList", []
                    )
                ]
            }
        return True

    async def _disconnect():
        client._source = "Local Speaker"
        client._connected_bluetooth = None
        client._connected_bluetooth_address = None
        client._bluetooth_state = {
            "pairedDeviceList": [
                {**device, "connected": False}
                for device in (client._bluetooth_state or {}).get(
                    "pairedDeviceList", []
                )
            ]
        }
        return True

    client.async_connect_bluetooth = AsyncMock(side_effect=_connect, return_value=True)
    client.async_disconnect_bluetooth = AsyncMock(
        side_effect=_disconnect, return_value=True
    )
    client.async_select_source = AsyncMock()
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
    assert _target_name(_client([_device("Phone")])) == "Phone"
    assert (
        _target_name(_client([_device("Phone"), _device("Tablet")], source="Tablet"))
        == "Tablet"
    )
    assert (
        _target_name(
            _client(
                [_device("Phone"), _device("Tablet")],
                source="Local Speaker",
                last_source="Phone",
            )
        )
        == "Phone"
    )
    assert (
        _target_name(
            _client([_device("Phone"), _device("Tablet")], source="Local Speaker")
        )
        == "Phone"
    )
    assert _target_name(_client([])) is None


def test_target_ignores_a_last_source_that_is_no_longer_paired():
    """A stale remembered device does not get selected."""
    client = _client(
        [_device("Phone"), _device("Tablet")],
        source="Local Speaker",
        last_source="Old phone",
    )
    assert _target_name(client) == "Phone"


def test_duplicate_peer_names_get_distinct_option_labels():
    """Two peers with the same name and address suffix still get unique labels."""
    device = _device("Phone", address="AA:BB:CC:DD:EE:01")
    client = _client([device, dict(device), dict(device)])

    options = bluetooth_option_devices(client)

    suffix = device["address"][-5:]
    assert len(options) == 3
    assert len(set(options)) == 3
    assert "Phone" not in options
    assert f"Phone ({suffix})" in options
    assert f"Phone ({suffix}-2)" in options
    assert f"Phone ({suffix}-3)" in options


@pytest.mark.parametrize(
    "state",
    [
        None,
        {},
        {"pairedDeviceList": None},
        {"pairedDeviceList": ["not a device"]},
        {"pairedDeviceList": [{}]},
        {"pairedDeviceList": [{"friendlyName": "Phone"}]},
        {
            "pairedDeviceList": [
                {
                    "friendlyName": "Phone",
                    "connected": True,
                    "profiles": "A2DP-SOURCE",
                }
            ]
        },
    ],
)
def test_invalid_bluetooth_state_shapes_are_rejected(state):
    """Every shape used by the readers is validated before caching."""
    assert is_valid_bluetooth_state(state) is False


def test_valid_empty_and_profile_less_states_are_accepted():
    """An empty list is valid; a peer without profiles is still a valid entry."""
    assert is_valid_bluetooth_state({"pairedDeviceList": []}) is True
    assert (
        is_valid_bluetooth_state(
            {"pairedDeviceList": [{"friendlyName": "Phone", "connected": False}]}
        )
        is True
    )


def test_malformed_paired_list_is_ignored():
    """A non-list pairedDeviceList is treated as no Bluetooth devices."""
    client = _client([])
    client._bluetooth_state = {"pairedDeviceList": "not a list"}

    assert bluetooth_source_names(client) == []
    assert bluetooth_connected(client) is False

    client._bluetooth_state = "not a dict"
    assert bluetooth_source_names(client) == []
    assert bluetooth_connected(client) is False


def test_duplicate_peer_names_resolve_by_address():
    """The connected address, not just the name, selects the right label."""
    first = _device("Phone", address=PHONE_ADDRESS)
    second = _device("Phone", address=TABLET_ADDRESS, connected=True)
    client = _client([first, second], source="Phone")
    client._connected_bluetooth = "Phone"
    client._connected_bluetooth_address = TABLET_ADDRESS
    entity = _select_entity(client)

    labels = entity.options
    assert entity.current_option == labels[1]
    assert entity.current_option != labels[0]

    client._last_bluetooth_source = "Phone"
    client._last_bluetooth_address = TABLET_ADDRESS
    assert bluetooth_target_device(client)["address"] == TABLET_ADDRESS


@pytest.mark.asyncio
async def test_duplicate_peer_names_connect_the_chosen_address():
    """Choosing the second same-named peer connects its address."""
    first = _device("Phone", address=PHONE_ADDRESS)
    second = _device("Phone", address=TABLET_ADDRESS)
    client = _client([first, second])
    entity = _select_entity(client)
    second_label = entity.options[1]

    await entity.async_select_option(second_label)

    client.async_connect_bluetooth.assert_awaited_once_with(TABLET_ADDRESS, "Phone")


def test_current_address_falls_back_to_the_connected_peer():
    """With an ambiguous name, the connected A2DP address is reported."""
    client = _client(
        [
            _device("Phone", address=PHONE_ADDRESS, connected=True),
            _device("Phone", address=TABLET_ADDRESS),
        ],
        source="Phone",
    )

    assert bluetooth_current_address(client) == PHONE_ADDRESS


def test_option_for_source_and_current_source_fallbacks():
    """The option mapping and remembered source handle unmatched values."""
    client = _client([_device("Phone", address="AA:BB:CC:DD:EE:01")])
    assert bluetooth_option_for_source(client, "Missing") is None
    assert bluetooth_option_for_source(client, None) is None
    assert bluetooth_option_for_source(client, "Phone", "wrong-address") == "Phone"

    client._source = "Local Speaker"
    client._connected_bluetooth = "Phone"
    assert bluetooth_current_source(client) == "Phone"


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
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone")]}
    assert entity.is_on is False

    client._source = None
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone")]}
    assert entity.is_on is False


def test_state_ignores_a_connected_device_that_is_not_an_audio_source():
    """A connected headset without A2DP-SOURCE is not the switch's state."""
    client = _client([_device("Headset", connected=True, profiles=["HFP"])])
    entity = _entity(client)
    assert entity.is_on is False


def test_real_client_ignores_hfp_only_remembered_device():
    """The player's derived connection name can be a non-source peer."""
    client = _real_client([_device("Headset", connected=True, profiles=["HFP"])])
    client._connected_bluetooth = client._get_connected_bluetooth()

    assert client._connected_bluetooth == "Headset"
    assert bluetooth_is_on(client) is False


def test_hfp_remembered_device_does_not_hide_connected_a2dp_peer():
    """A stale HFP name must not turn off a real connected A2DP source."""
    client = _client(
        [
            _device("Headset", connected=True, profiles=["HFP"]),
            _device("Phone", connected=True),
        ],
        source="Local Speaker",
    )
    client._connected_bluetooth = "Headset"

    assert bluetooth_is_on(client) is True


def test_remembered_address_skips_unusable_connected_peers():
    """The address comes from the same usable peer as the remembered name."""
    client = _real_client(
        [
            _device("Phone", address="", connected=True),
            _device("Phone", address=TABLET_ADDRESS, connected=True),
        ]
    )

    client._remember_bluetooth_source()

    assert client._last_bluetooth_source == "Phone"
    assert client._last_bluetooth_address == TABLET_ADDRESS


def test_remembered_source_uses_the_first_usable_a2dp_peer():
    """A connected headset listed first does not hide the last audio source."""
    client = _real_client(
        [
            _device("Headset", connected=True, profiles=["HFP"]),
            _device("Phone", connected=True),
        ]
    )

    client._remember_bluetooth_source()

    assert client._last_bluetooth_source == "Phone"
    assert client._last_bluetooth_address == PHONE_ADDRESS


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

    client._bluetooth_state = {}
    assert entity.available is False

    client._bluetooth_state = {"pairedDeviceList": []}
    assert entity.available is True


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
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone")]}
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

    client.async_connect_bluetooth.assert_awaited_once_with(TABLET_ADDRESS, "Tablet")
    assert client._source == "Tablet"
    assert entity.is_on is True
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_turn_on_uses_the_only_source():
    """A single paired device needs no previous selection."""
    client = _client([_device("Phone")])
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_connect_bluetooth.assert_awaited_once_with(PHONE_ADDRESS, "Phone")
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_turn_on_does_nothing_when_already_connected():
    """An already connected source is not connected again."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_connect_bluetooth.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_without_paired_source_raises():
    """There is nothing to connect to."""
    client = _client([])
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="No paired Bluetooth"):
        await entity.async_turn_on()

    client.async_connect_bluetooth.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_with_several_sources_uses_the_first():
    """With no remembered source the first paired device gets connected."""
    client = _client([_device("Phone"), _device("Tablet")])
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_connect_bluetooth.assert_awaited_once_with(PHONE_ADDRESS, "Phone")
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_turn_on_falls_back_to_single_source_after_stale_last_source():
    """A stale remembered device does not block the only valid source."""
    client = _client([_device("Phone")], last_source="Old phone")
    entity = _entity(client)

    await entity.async_turn_on()

    client.async_connect_bluetooth.assert_awaited_once_with(PHONE_ADDRESS, "Phone")


@pytest.mark.asyncio
async def test_turn_off_disconnects_and_returns_to_the_local_speaker():
    """Turning off calls the client's confirmed disconnect path."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_disconnect_bluetooth.assert_awaited_once()
    assert client._source == "Local Speaker"
    assert entity.is_on is False
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_turn_off_is_a_noop_when_already_local():
    """An already disconnected Echo is not asked again."""
    client = _client([])
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_disconnect_bluetooth.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_off_still_disconnects_when_state_is_unknown():
    """A stale connected source is cleaned up even if is_on is unknown."""
    client = _client([])
    client._source = None
    entity = _entity(client)

    await entity.async_turn_off()

    client.async_disconnect_bluetooth.assert_awaited_once()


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
async def test_setup_registers_and_deduplicates_the_switch(mock_hass, account):
    """The real add_devices callback updates the runtime switch registry."""
    _add_echo(account)
    entry = SimpleNamespace(
        data={"email": EMAIL}, options={}, async_on_unload=MagicMock()
    )
    scheduled = []

    def callback(entities, _update_before_add):
        scheduled.extend(entities)

    assert await switch_platform.async_setup_entry(mock_hass, entry, callback)
    registered = account["entities"]["switch"][SERIAL]["bluetooth"]
    assert registered in scheduled
    assert registered.unique_id == f"{SERIAL}_bluetooth"

    count = len(scheduled)
    assert await switch_platform.async_setup_entry(mock_hass, entry, callback)
    assert len(scheduled) == count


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
    assert connect.call_args.args[1] == (
        f"{switch_platform.ALEXA_DOMAIN}_{switch_platform.hide_email(EMAIL)}"[0:32]
    )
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


def test_event_ignores_unrelated_and_other_device_events():
    """Only Bluetooth events for this Echo republish the switch."""
    entity = _entity(_client([]))
    entity.schedule_update_ha_state.reset_mock()

    entity._handle_event(None)
    entity._handle_event({"player_state": {"dopplerId": {"deviceSerialNumber": "X"}}})
    entity._handle_event(
        {
            "player_state": {
                "dopplerConnectionState": "ONLINE",
                "dopplerId": {"deviceSerialNumber": "OTHER"},
            }
        }
    )
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": "OTHER"}})
    entity._handle_event({"bluetooth_source": "Phone", "bluetooth_serial": "OTHER"})
    entity._handle_event(
        {
            "bluetooth_source": "Phone",
            "bluetooth_serial": SERIAL,
            "url": "amazon.co.uk",
        }
    )
    entity.schedule_update_ha_state.assert_not_called()

    entity._handle_event(
        {
            "player_state": {
                "dopplerConnectionState": "ONLINE",
                "dopplerId": {"deviceSerialNumber": SERIAL},
            }
        }
    )
    entity.schedule_update_ha_state.assert_called_once()

    entity.schedule_update_ha_state.reset_mock()
    entity._handle_event({"availability_update": True})
    entity.schedule_update_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# Media player source memory
# ---------------------------------------------------------------------------


def _real_client(paired):
    """Create an AlexaClient with no hass, so API calls are awaited directly."""
    client = AlexaClient(None, LOGIN)
    client.hass = None
    client._device_serial_number = SERIAL
    client._bluetooth_state = {"pairedDeviceList": paired}
    client._source = "Local Speaker"
    client._source_list = ["Local Speaker", "Phone", "Tablet"]
    client._connected_bluetooth = None
    client._connected_bluetooth_address = None
    client._last_bluetooth_source = None
    client._last_bluetooth_address = None
    client.async_update = AsyncMock()
    client.alexa_api.set_bluetooth = AsyncMock()
    client.alexa_api.disconnect_bluetooth = AsyncMock()
    client.schedule_update_ha_state = MagicMock()
    client._confirm_bluetooth_connected = AsyncMock(return_value=True)
    client._confirm_bluetooth_disconnected = AsyncMock(return_value=True)
    return client


@pytest.mark.asyncio
async def test_select_source_remembers_the_last_bluetooth_source():
    """Selecting a Bluetooth source records it for the switch to reuse."""
    client = _real_client([_device("Phone"), _device("Tablet")])

    await client.async_select_source("Tablet")

    client.alexa_api.set_bluetooth.assert_awaited_once_with(TABLET_ADDRESS)
    assert client._source == "Tablet"
    assert client._connected_bluetooth == "Tablet"
    assert client._connected_bluetooth_address == TABLET_ADDRESS
    assert client._last_bluetooth_source == "Tablet"
    assert client._last_bluetooth_address == TABLET_ADDRESS


@pytest.mark.asyncio
async def test_select_source_local_keeps_the_last_bluetooth_source():
    """Disconnecting does not forget which device to reconnect to."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    client._last_bluetooth_source = "Phone"
    client._last_bluetooth_address = PHONE_ADDRESS

    await client.async_select_source("Local Speaker")

    client.alexa_api.disconnect_bluetooth.assert_awaited_once()
    assert client._source == "Local Speaker"
    assert client._connected_bluetooth is None
    assert client._connected_bluetooth_address is None
    assert client._last_bluetooth_source == "Phone"
    assert client._last_bluetooth_address == PHONE_ADDRESS


@pytest.mark.asyncio
async def test_select_unknown_source_raises():
    """An unknown source is rejected without touching the remembered device."""
    client = _real_client([_device("Phone")])
    client._last_bluetooth_source = "Phone"

    with pytest.raises(ServiceValidationError, match="Unknown Bluetooth source"):
        await client.async_select_source("Missing")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_select_source_rejects_a_non_a2dp_peer():
    """A source that is not usable as an A2DP output is rejected."""
    client = _real_client([_device("Headset", profiles=["HFP"])])

    with pytest.raises(ServiceValidationError, match="Unknown Bluetooth source"):
        await client.async_select_source("Headset")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"


@pytest.mark.asyncio
async def test_select_source_without_address_is_rejected():
    """A paired entry without an address cannot be connected."""
    client = _real_client([_device("NoAddress", address="")])
    client._last_bluetooth_source = "Phone"

    with pytest.raises(ServiceValidationError, match="Unknown Bluetooth source"):
        await client.async_select_source("NoAddress")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_select_source_tolerates_a_malformed_paired_list():
    """A non-list cached payload is rejected without raising unexpectedly."""
    client = _real_client([])
    client._bluetooth_state = {"pairedDeviceList": "not a list"}

    with pytest.raises(ServiceValidationError, match="Unknown Bluetooth source"):
        await client.async_select_source("Phone")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"


def test_connected_source_predicate_tolerates_malformed_entries():
    """The A2DP predicate ignores non-dict entries and bad lists."""
    client = _real_client([])
    client._bluetooth_state = {
        "pairedDeviceList": [{}, "not a device", {"connected": True}]
    }

    assert client._has_connected_bluetooth_source is False

    client._bluetooth_state = {"pairedDeviceList": "not a list"}
    assert client._has_connected_bluetooth_source is False


@pytest.mark.asyncio
async def test_select_source_without_bluetooth_state_is_rejected():
    """A client that has not refreshed Bluetooth data rejects the source."""
    client = _real_client([])
    client._bluetooth_state = None

    with pytest.raises(ServiceValidationError, match="Unknown Bluetooth source"):
        await client.async_select_source("Phone")

    client.alexa_api.set_bluetooth.assert_not_awaited()
    assert client._source == "Local Speaker"


def test_confirmed_state_is_stored_in_the_account_device_cache():
    """A later media-player refresh sees the confirmed Bluetooth state."""
    client = _real_client([])
    client.hass = MagicMock()
    account = {
        "devices": {
            "media_player": {SERIAL: {"bluetooth_state": {"pairedDeviceList": []}}}
        }
    }
    install_account(client.hass, EMAIL, account)
    state = {"pairedDeviceList": [_device("Phone", connected=True)]}
    client._bluetooth_state = state

    client._store_bluetooth_state()

    assert account["devices"]["media_player"][SERIAL]["bluetooth_state"] is state


def test_bluetooth_name_for_address_and_empty_helpers():
    """The address lookup and connected helpers handle empty/malformed data."""
    client = _real_client([_device("Phone")])

    assert client._bluetooth_name_for_address(PHONE_ADDRESS) == "Phone"
    assert client._bluetooth_name_for_address("missing") is None
    assert client._get_connected_bluetooth_address() is None
    assert client._get_bluetooth_list() == ["Phone"]

    client._bluetooth_state = {"pairedDeviceList": "not a list"}
    assert client._bluetooth_name_for_address(PHONE_ADDRESS) is None


@pytest.mark.asyncio
async def test_connect_without_explicit_source_resolves_the_name():
    """The client can resolve the friendly name from the confirmed address."""
    client = _real_client([_device("Phone")])

    await client.async_connect_bluetooth(PHONE_ADDRESS)

    assert client._source == "Phone"
    assert client._last_bluetooth_source == "Phone"


def test_source_helpers_tolerate_malformed_entries():
    """A malformed cached entry cannot break the source properties."""
    client = _real_client([])
    client._bluetooth_state = {
        "pairedDeviceList": [{}, "not a device", {"friendlyName": None}]
    }

    assert client._get_source() == "Local Speaker"
    assert client._get_source_list() == ["Local Speaker"]
    assert client._get_connected_bluetooth() is None
    assert client._get_bluetooth_list() == []


def test_source_helpers_expose_only_a2dp_devices():
    """The media player source helpers keep the existing Bluetooth filtering."""
    client = _real_client(
        [
            _device("Phone", connected=True),
            _device("Tablet"),
            _device("Headset", profiles=["HFP"]),
            _device("NoAddress", address=""),
        ]
    )

    assert client._get_source() == "Phone"
    assert client._get_source_list() == ["Local Speaker", "Phone", "Tablet"]
    assert client._get_connected_bluetooth() == "Phone"

    client._bluetooth_state = {"pairedDeviceList": [_device("Tablet")]}
    assert client._get_source() == "Local Speaker"
    assert client._get_connected_bluetooth() is None


@pytest.mark.asyncio
async def test_select_source_awaits_the_api_before_committing():
    """A connection is awaited and only then reflected in local state."""
    client = _real_client([_device("Phone")])
    client.hass = MagicMock()
    client.hass.async_create_task = MagicMock()

    with patch.object(media_player_platform, "async_dispatcher_send") as dispatch:
        await client.async_select_source("Phone")

    client.alexa_api.set_bluetooth.assert_awaited_once_with(PHONE_ADDRESS)
    client.hass.async_create_task.assert_not_called()
    assert client._source == "Phone"
    assert client._last_bluetooth_source == "Phone"
    dispatch.assert_called_once()
    assert dispatch.call_args.args[1] == (
        f"{media_player_platform.ALEXA_DOMAIN}_"
        f"{media_player_platform.hide_email(EMAIL)}"[0:32]
    )
    assert dispatch.call_args.args[2] == {
        "bluetooth_source": "Phone",
        "bluetooth_serial": SERIAL,
        "url": "amazon.com",
    }


@pytest.mark.asyncio
async def test_connection_failure_keeps_state_and_allows_retry():
    """A failed request does not report success or suppress a retry."""
    client = _real_client([_device("Phone")])
    client.alexa_api.set_bluetooth.side_effect = RuntimeError("connection failed")

    with pytest.raises(RuntimeError, match="connection failed"):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source is None

    client.alexa_api.set_bluetooth = AsyncMock()
    await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_with_hass_awaits_the_api():
    """Disconnecting is awaited even when a hass is available."""
    client = _real_client([_device("Phone", connected=True)])
    client.hass = MagicMock()
    client.hass.async_create_task = MagicMock()

    with patch.object(media_player_platform, "async_dispatcher_send"):
        await client.async_select_source("Local Speaker")

    client.alexa_api.disconnect_bluetooth.assert_awaited_once()
    client.hass.async_create_task.assert_not_called()
    assert client._source == "Local Speaker"


def test_observed_connection_is_remembered_for_reconnect():
    """A source connected outside HA is retained for the next switch-on."""
    client = _real_client([_device("Phone"), _device("Tablet", connected=True)])
    client._source = "Local Speaker"
    client._connected_bluetooth = "Tablet"

    client._remember_bluetooth_source()

    assert client._last_bluetooth_source == "Tablet"
    assert client._last_bluetooth_address == TABLET_ADDRESS


@pytest.mark.asyncio
async def test_connect_is_only_committed_after_amazon_confirms(monkeypatch):
    """A readback of the fresh Bluetooth state gates the state update."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    state = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value=state,
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"
    assert client._connected_bluetooth_address == PHONE_ADDRESS
    assert client._last_bluetooth_source == "Phone"
    assert client._last_bluetooth_address == PHONE_ADDRESS


@pytest.mark.asyncio
async def test_rejected_connection_does_not_commit_or_block_retry(monkeypatch):
    """Amazon returning the peer as disconnected keeps the switch retryable."""
    client = _real_client([_device("Phone")])
    original_state = client._bluetooth_state
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    state = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=False)],
            }
        ]
    }

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            return_value=state,
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._bluetooth_state is original_state
    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source is None

    client.alexa_api.set_bluetooth = AsyncMock()
    client._confirm_bluetooth_connected = AsyncMock(return_value=True)
    await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")
    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_read_bluetooth_state_handles_bad_or_foreign_payloads():
    """A missing or unrelated Bluetooth payload is not this Echo's state."""
    client = _real_client([])

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert await client._read_bluetooth_state() is None

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value={"bluetoothStates": [{"deviceSerialNumber": "OTHER"}]},
    ):
        assert await client._read_bluetooth_state() is None

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value={"bluetoothStates": "not a list"},
    ):
        assert await client._read_bluetooth_state() is None

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value={
            "bluetoothStates": [
                {"deviceSerialNumber": SERIAL, "pairedDeviceList": None}
            ]
        },
    ):
        assert await client._read_bluetooth_state() is None

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value={
            "bluetoothStates": [
                {"deviceSerialNumber": SERIAL, "pairedDeviceList": [{}]}
            ]
        },
    ):
        assert await client._read_bluetooth_state() is None

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value={
            "bluetoothStates": [{"deviceSerialNumber": SERIAL, "pairedDeviceList": []}]
        },
    ):
        assert await client._read_bluetooth_state() == {
            "deviceSerialNumber": SERIAL,
            "pairedDeviceList": [],
        }


@pytest.mark.asyncio
async def test_malformed_readback_is_not_cached_and_allows_retry(monkeypatch):
    """An invalid readback does not poison the cache or block a retry."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    original = client._bluetooth_state
    malformed = {
        "bluetoothStates": [
            {"deviceSerialNumber": SERIAL, "pairedDeviceList": "not a list"}
        ]
    }

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            return_value=malformed,
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._bluetooth_state is original
    assert client._source == "Local Speaker"

    connected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }
    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value=connected,
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_requires_a_valid_paired_list(monkeypatch):
    """A missing paired list is a failed read, while [] confirms success."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    del client._confirm_bluetooth_disconnected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    missing = {"bluetoothStates": [{"deviceSerialNumber": SERIAL}]}

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            return_value=missing,
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_disconnect_bluetooth()

    assert client._source == "Phone"

    empty = {
        "bluetoothStates": [{"deviceSerialNumber": SERIAL, "pairedDeviceList": []}]
    }
    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        return_value=empty,
    ):
        await client.async_disconnect_bluetooth()

    assert client._source == "Local Speaker"


@pytest.mark.asyncio
async def test_connect_confirmation_retries_a_transport_error(monkeypatch):
    """A transient readback failure is retried before giving up."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 2)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    connected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        side_effect=[AlexapyConnectionError("offline"), connected],
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_confirmation_retries_a_transport_error(monkeypatch):
    """A transient readback failure during disconnect is retried."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    del client._confirm_bluetooth_disconnected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 2)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    empty = {
        "bluetoothStates": [{"deviceSerialNumber": SERIAL, "pairedDeviceList": []}]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        side_effect=[AlexapyConnectionError("offline"), empty],
    ):
        await client.async_disconnect_bluetooth()

    assert client._source == "Local Speaker"


@pytest.mark.asyncio
async def test_connect_confirmation_retries_a_rate_limit(monkeypatch):
    """A 429 during readback is retried within the bounded attempts."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 2)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    connected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        side_effect=[AlexapyTooManyRequestsError("429"), connected],
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_connect_confirmation_fails_after_transport_errors(monkeypatch):
    """A persistent transport failure leaves the source state untouched."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            side_effect=AlexapyConnectionError("offline"),
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source is None


@pytest.mark.asyncio
async def test_connect_login_error_is_handled(monkeypatch):
    """An expired login on the client method runs the relogin path."""
    client = _real_client([_device("Phone")])
    client.alexa_api.set_bluetooth = AsyncMock(side_effect=AlexapyLoginError("expired"))
    monkeypatch.setattr(LOGIN, "test_loggedin", AsyncMock(return_value=True))

    await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Local Speaker"
    assert client._last_bluetooth_source is None


@pytest.mark.asyncio
async def test_select_source_rejects_an_unconfirmed_connection():
    """A client method returning None (e.g. login failure) is an error."""
    client = _real_client([_device("Phone")])
    client.async_connect_bluetooth = AsyncMock(return_value=None)

    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await client.async_select_source("Phone")

    assert client._source == "Local Speaker"


@pytest.mark.asyncio
async def test_select_source_rejects_an_unconfirmed_disconnect():
    """A client disconnect returning None is reported as an error."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    client.async_disconnect_bluetooth = AsyncMock(return_value=None)

    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await client.async_select_source("Local Speaker")

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_turn_on_unconfirmed_result_does_not_publish_success():
    """A None result from the client is not treated as a successful turn-on."""
    client = _client([_device("Phone")])
    client.async_connect_bluetooth = AsyncMock(return_value=None)
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await entity.async_turn_on()

    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_off_unconfirmed_result_does_not_publish_success():
    """A None result from the client is not treated as a successful turn-off."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    client.async_disconnect_bluetooth = AsyncMock(return_value=None)
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await entity.async_turn_off()

    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_select_option_unconfirmed_result_does_not_publish_success():
    """The select does not publish success when the client returns None."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    client.async_connect_bluetooth = AsyncMock(return_value=None)
    entity = _select_entity(client)

    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await entity.async_select_option("Phone")

    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_failure_does_not_publish_success():
    """An entity-level connect failure does not write a new state."""
    client = _client([_device("Phone")])
    client.async_connect_bluetooth.side_effect = HomeAssistantError("rejected")
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="rejected"):
        await entity.async_turn_on()

    entity.async_write_ha_state.assert_not_called()
    assert entity.is_on is False


@pytest.mark.asyncio
async def test_turn_off_failure_does_not_publish_success():
    """An entity-level disconnect failure does not write a new state."""
    client = _client([_device("Phone", connected=True)], source="Phone")
    client.async_disconnect_bluetooth.side_effect = HomeAssistantError("rejected")
    entity = _entity(client)

    with pytest.raises(HomeAssistantError, match="rejected"):
        await entity.async_turn_off()

    entity.async_write_ha_state.assert_not_called()
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_connect_confirmation_retries_until_the_peer_appears(monkeypatch):
    """A connection that appears on the second read is accepted."""
    client = _real_client([_device("Phone")])
    del client._confirm_bluetooth_connected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 2)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    disconnected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=False)],
            }
        ]
    }
    connected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        side_effect=[disconnected, connected],
    ):
        await client.async_connect_bluetooth(PHONE_ADDRESS, "Phone")

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_is_only_committed_after_amazon_confirms(monkeypatch):
    """A confirmed disconnect clears the source and remembers the peer."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    client._connected_bluetooth = "Phone"
    client._last_bluetooth_source = "Phone"
    del client._confirm_bluetooth_disconnected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 2)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    still_connected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }
    disconnected = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=False)],
            }
        ]
    }

    with patch.object(
        media_player_platform.AlexaAPI,
        "get_bluetooth",
        new_callable=AsyncMock,
        side_effect=[still_connected, disconnected],
    ):
        await client.async_disconnect_bluetooth()

    assert client._source == "Local Speaker"
    assert client._connected_bluetooth is None
    assert client._connected_bluetooth_address is None
    assert client._last_bluetooth_source == "Phone"


@pytest.mark.asyncio
async def test_disconnect_is_not_confirmed_while_any_peer_remains(monkeypatch):
    """A headset still connected means the disconnect did not take effect."""
    client = _real_client([_device("Phone", connected=True)])
    client._source = "Phone"
    client._connected_bluetooth = "Phone"
    del client._confirm_bluetooth_disconnected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    state = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [
                    _device("Phone", connected=False),
                    _device("Headset", connected=True, profiles=["HFP"]),
                ],
            }
        ]
    }

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            return_value=state,
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_disconnect_bluetooth()

    assert client._source == "Phone"


@pytest.mark.asyncio
async def test_rejected_disconnect_keeps_the_reported_source(monkeypatch):
    """A disconnect that Amazon has not applied must not report off."""
    client = _real_client([_device("Phone", connected=True)])
    original_state = client._bluetooth_state
    client._source = "Phone"
    client._connected_bluetooth = "Phone"
    del client._confirm_bluetooth_disconnected
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_ATTEMPTS", 1)
    monkeypatch.setattr(media_player_platform, "BLUETOOTH_CONFIRM_DELAY", 0)
    state = {
        "bluetoothStates": [
            {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [_device("Phone", connected=True)],
            }
        ]
    }

    with (
        patch.object(
            media_player_platform.AlexaAPI,
            "get_bluetooth",
            new_callable=AsyncMock,
            return_value=state,
        ),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await client.async_disconnect_bluetooth()

    assert client._bluetooth_state is original_state
    assert client._source == "Phone"
    assert client._connected_bluetooth == "Phone"


def test_peer_named_local_speaker_gets_a_distinct_select_label():
    """A real peer named Local Speaker is selectable, not a disconnect."""
    client = _client(
        [_device("Local Speaker", address="AA:BB:CC:DD:EE:09", connected=True)],
        source="Local Speaker",
    )
    entity = _select_entity(client)
    label = entity.options[0]

    assert label != "Local Speaker"
    assert label.startswith("Local Speaker (")
    assert entity.current_option == label


@pytest.mark.asyncio
async def test_peer_named_local_speaker_connects_by_address():
    """Selecting the colliding peer connects it instead of disconnecting."""
    address = "AA:BB:CC:DD:EE:09"
    client = _client(
        [_device("Local Speaker", address=address, connected=True)],
        source="Local Speaker",
    )
    entity = _select_entity(client)
    label = entity.options[0]

    await entity.async_select_option(label)

    client.async_connect_bluetooth.assert_awaited_once_with(address, "Local Speaker")
    client.async_disconnect_bluetooth.assert_not_awaited()


def test_switch_handles_a_peer_named_local_speaker():
    """The reserved name does not hide a real connected peer."""
    address = "AA:BB:CC:DD:EE:09"
    client = _client(
        [_device("Local Speaker", address=address, connected=True)],
        source="Local Speaker",
    )
    assert bluetooth_is_on(client) is True

    client._bluetooth_state = {
        "pairedDeviceList": [_device("Local Speaker", address=address, connected=False)]
    }
    client._connected_bluetooth = "Local Speaker"
    entity = _entity(client)

    assert entity.is_on is False
    assert bluetooth_is_on(client) is False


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
async def test_select_setup_registers_and_deduplicates(mock_hass, account):
    """The real add_devices callback updates the runtime select registry."""
    _add_echo(account)
    entry = SimpleNamespace(
        data={"email": EMAIL}, options={}, async_on_unload=MagicMock()
    )
    scheduled = []

    def callback(entities, _update_before_add):
        scheduled.extend(entities)

    assert await select_platform.async_setup_entry(mock_hass, entry, callback)
    registered = [
        select
        for select in account["entities"]["select"]
        if select.unique_id == f"{SERIAL}_bluetooth_source"
    ]
    assert len(registered) == 1
    assert registered[0] in scheduled

    assert await select_platform.async_setup_entry(mock_hass, entry, callback)
    assert (
        len(
            [
                select
                for select in account["entities"]["select"]
                if select.unique_id == f"{SERIAL}_bluetooth_source"
            ]
        )
        == 1
    )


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
    client._bluetooth_state = {"pairedDeviceList": [_device("Phone", connected=True)]}
    assert entity.available is True

    client._source = "Local Speaker"
    client._connected_bluetooth = "Phone"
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

    client.async_connect_bluetooth.assert_awaited_once_with(TABLET_ADDRESS, "Tablet")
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

    client.async_connect_bluetooth.assert_not_awaited()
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
    assert connect.call_args.args[1] == (
        f"{select_platform.ALEXA_DOMAIN}_{select_platform.hide_email(EMAIL)}"[0:32]
    )
    unsub.assert_not_called()
    entity._call_on_remove_callbacks()
    unsub.assert_called_once()


def test_select_event_before_an_entity_id_is_assigned_is_harmless():
    """A push that arrives during startup does not raise."""
    entity = _select_entity(_client([]))
    entity.schedule_update_ha_state.side_effect = select_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


def test_select_event_ignores_unrelated_and_other_device_events():
    """Only Bluetooth events for this Echo republish the select."""
    entity = _select_entity(_client([]))
    entity.schedule_update_ha_state.reset_mock()

    entity._handle_event(None)
    entity._handle_event({"player_state": {"dopplerId": {"deviceSerialNumber": "X"}}})
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": "OTHER"}})
    entity._handle_event({"bluetooth_source": "Phone", "bluetooth_serial": "OTHER"})
    entity._handle_event(
        {
            "bluetooth_source": "Phone",
            "bluetooth_serial": SERIAL,
            "url": "amazon.co.uk",
        }
    )
    entity.schedule_update_ha_state.assert_not_called()

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})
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
