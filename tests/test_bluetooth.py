"""Tests for the per-Echo Bluetooth switch and source select."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import (
    select as select_platform,
    switch as switch_platform,
)
from custom_components.alexa_media.const import LOCAL_SPEAKER
from custom_components.alexa_media.media_player import AlexaClient
from custom_components.alexa_media.select import BluetoothSourceSelect
from custom_components.alexa_media.switch import BluetoothSwitch

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"
SIGNAL = f"{switch_platform.ALEXA_DOMAIN}_{switch_platform.hide_email(EMAIL)}"[0:32]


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


def _bt_label(name, address):
    """Return a duplicate Bluetooth label with its stable address suffix."""
    suffix = AlexaClient._bluetooth_suffix({"address": address})
    return f"{name} ({suffix})"


def _client(
    *, source=LOCAL_SPEAKER, connected=False, available=True, sync_connection=True
):
    """Return a media player client with a paired phone and tablet."""
    client = SimpleNamespace(
        unique_id=SERIAL,
        device_serial_number=SERIAL,
        device_name="Kitchen Echo",
        available=available,
        assumed_state=False,
        _login=LOGIN,
        source=source,
        source_list=[LOCAL_SPEAKER, "Phone", "Tablet"],
        _has_connected_bluetooth_source=connected,
        _connected_bluetooth=(
            source if connected and source != LOCAL_SPEAKER else None
        ),
        _sync_connection=sync_connection,
        schedule_update_ha_state=MagicMock(),
        async_update=AsyncMock(),
    )

    async def _select(selected):
        client.source = selected
        if not client._sync_connection:
            return
        client._has_connected_bluetooth_source = selected != LOCAL_SPEAKER
        client._connected_bluetooth = selected if selected != LOCAL_SPEAKER else None

    client.async_select_source = AsyncMock(side_effect=_select)

    def _find_bluetooth_source(source):
        if source in client.source_list and source != LOCAL_SPEAKER:
            return source, object()
        return None, None

    client._find_bluetooth_source = _find_bluetooth_source

    def _get_source():
        if client._has_connected_bluetooth_source and client._connected_bluetooth:
            return client._connected_bluetooth
        return LOCAL_SPEAKER

    client._get_source = _get_source
    return client


def _switch(client):
    entity = BluetoothSwitch(client)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.schedule_update_ha_state = MagicMock()
    return entity


def _select(client):
    entity = BluetoothSourceSelect(client)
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


def _entry():
    return SimpleNamespace(
        data={"email": EMAIL}, options={}, async_on_unload=MagicMock()
    )


def test_switch_state_follows_the_bluetooth_connection():
    client = _client(source="Phone", connected=True)
    entity = _switch(client)

    assert entity.available is True
    assert entity.is_on is True
    assert entity.icon == "mdi:bluetooth"
    assert entity.extra_state_attributes == {
        "connected_device": "Phone",
        "paired_devices": ["Phone", "Tablet"],
    }

    client.source = LOCAL_SPEAKER
    client._has_connected_bluetooth_source = False
    client._connected_bluetooth = None
    assert entity.is_on is False
    assert entity.icon == "mdi:bluetooth-off"
    assert entity.extra_state_attributes["connected_device"] is None


def test_switch_uses_the_connection_snapshot_for_a_newly_paired_source():
    client = _client(source=LOCAL_SPEAKER, connected=True)
    client._connected_bluetooth = "Phone"
    entity = _switch(client)

    assert entity.is_on is True
    assert entity.extra_state_attributes["connected_device"] == "Phone"


def test_switch_unavailable_with_the_echo():
    client = _client(available=False)
    entity = _switch(client)
    assert entity.available is False


def test_switch_available_only_with_a_paired_bluetooth_source():
    client = _client()
    entity = _switch(client)

    assert entity.available is True
    client.source_list = [LOCAL_SPEAKER]
    assert entity.available is False
    client.source_list = [LOCAL_SPEAKER, "Phone"]
    assert entity.available is True
    client.available = False
    assert entity.available is False


def test_switch_assumed_state_follows_the_player():
    client = _client()
    entity = _switch(client)
    assert entity.assumed_state is False
    client.assumed_state = True
    assert entity.assumed_state is True


@pytest.mark.asyncio
async def test_switch_turn_on_is_a_noop_when_already_on():
    client = _client(source="Phone", connected=True)
    entity = _switch(client)

    await entity.async_turn_on()

    client.async_select_source.assert_not_awaited()
    entity.schedule_update_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_switch_turns_on_the_first_paired_source():
    client = _client()
    entity = _switch(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Phone")
    assert entity.is_on is True
    entity.schedule_update_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_switch_turns_off_the_current_source():
    client = _client(source="Phone", connected=True)
    entity = _switch(client)

    await entity.async_turn_off()

    client.async_select_source.assert_awaited_once_with(LOCAL_SPEAKER)
    assert entity.is_on is False
    entity.schedule_update_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_switch_disconnects_before_the_connection_snapshot_updates():
    client = _client(sync_connection=False)
    entity = _switch(client)

    await entity.async_turn_on()
    assert client.source == "Phone"
    assert entity.is_on is False

    await entity.async_turn_off()

    assert [call.args[0] for call in client.async_select_source.await_args_list] == [
        "Phone",
        LOCAL_SPEAKER,
    ]


@pytest.mark.asyncio
async def test_switch_connects_before_the_connection_snapshot_updates():
    client = _client(source="Phone", connected=True, sync_connection=False)
    client.source = LOCAL_SPEAKER
    entity = _switch(client)

    await entity.async_turn_on()

    client.async_select_source.assert_awaited_once_with("Phone")
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_switch_retries_a_connection_that_did_not_take_effect():
    client = _client(sync_connection=False)
    entity = _switch(client)

    await entity.async_turn_on()
    await entity.async_turn_on()

    assert [call.args[0] for call in client.async_select_source.await_args_list] == [
        "Phone",
        "Phone",
    ]


@pytest.mark.asyncio
async def test_switch_retries_a_disconnect_that_did_not_take_effect():
    client = _client(source="Phone", connected=True, sync_connection=False)
    entity = _switch(client)

    await entity.async_turn_off()
    await entity.async_turn_off()

    assert [call.args[0] for call in client.async_select_source.await_args_list] == [
        LOCAL_SPEAKER,
        LOCAL_SPEAKER,
    ]


def test_switch_does_not_report_a_connected_peer_that_is_not_a_source():
    client = _client(source=LOCAL_SPEAKER, connected=True)
    client._connected_bluetooth = "Headset"
    entity = _switch(client)

    assert entity.is_on is True
    assert entity.extra_state_attributes["connected_device"] is None


@pytest.mark.asyncio
async def test_switch_turn_off_is_a_noop_when_off():
    client = _client()
    entity = _switch(client)

    await entity.async_turn_off()

    client.async_select_source.assert_not_awaited()
    entity.schedule_update_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_switch_without_paired_sources_raises():
    client = _client()
    client.source_list = [LOCAL_SPEAKER]
    entity = _switch(client)

    assert entity.available is False
    with pytest.raises(HomeAssistantError, match="No paired Bluetooth"):
        await entity.async_turn_on()

    client.async_select_source.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_update_publishes_the_client_state():
    entity = _switch(_client())
    entity.schedule_update_ha_state.reset_mock()

    await entity.async_update()

    entity.schedule_update_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_switch_update_before_entity_id_is_harmless():
    entity = _switch(_client())
    entity.schedule_update_ha_state.side_effect = switch_platform.NoEntitySpecifiedError

    await entity.async_update()


def test_select_options_and_current_option_follow_the_player():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    assert entity.options == ["Phone", "Tablet"]
    assert entity.current_option == "Phone"
    assert entity.available is True

    client.source = "Tablet"
    client._connected_bluetooth = "Tablet"
    assert entity.current_option == "Tablet"

    client.source = LOCAL_SPEAKER
    client._has_connected_bluetooth_source = False
    client._connected_bluetooth = None
    assert entity.current_option is None


def test_select_is_unavailable_while_bluetooth_is_off():
    client = _client()
    entity = _select(client)
    assert entity.available is False

    client._has_connected_bluetooth_source = True
    assert entity.available is True

    client.available = False
    assert entity.available is False


def test_select_uses_the_connection_snapshot_for_a_newly_paired_source():
    client = _client(source=LOCAL_SPEAKER, connected=True)
    client._connected_bluetooth = "Phone"
    entity = _select(client)

    assert entity.available is True
    assert entity.current_option == "Phone"
    assert entity.extra_state_attributes["connected_device"] == "Phone"


def test_select_ignores_a_connected_peer_that_is_not_paired():
    client = _client(source=LOCAL_SPEAKER, connected=True)
    client._connected_bluetooth = "Headset"
    entity = _select(client)

    assert entity.available is True
    assert entity.current_option is None
    assert entity.extra_state_attributes["connected_device"] is None


def test_select_attributes_and_assumed_state():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    assert entity.extra_state_attributes == {
        "connected_device": "Phone",
        "paired_devices": ["Phone", "Tablet"],
    }
    assert entity.assumed_state is False
    client.assumed_state = True
    assert entity.assumed_state is True


@pytest.mark.asyncio
async def test_select_option_connects_the_chosen_source():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    await entity.async_select_option("Tablet")

    client.async_select_source.assert_awaited_once_with("Tablet")
    assert client.source == "Tablet"
    assert entity.current_option == "Tablet"
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_select_service_rejects_a_renamed_option():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    with pytest.raises(ServiceValidationError):
        await entity.async_handle_select_option("Phone #1")

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_select_waits_for_confirmed_source_after_requesting_a_change():
    client = _client(source="Phone", connected=True, sync_connection=False)
    entity = _select(client)

    await entity.async_select_option("Tablet")

    assert client.source == "Tablet"
    assert entity.current_option == "Phone"

    client._connected_bluetooth = "Tablet"
    assert entity.current_option == "Tablet"


def test_switch_ignores_unconfirmed_source_change():
    client = _client(source="Phone", connected=True, sync_connection=False)
    entity = _switch(client)

    client.source = "Tablet"
    assert entity.extra_state_attributes["connected_device"] == "Phone"

    client._connected_bluetooth = "Tablet"
    assert entity.extra_state_attributes["connected_device"] == "Tablet"


def test_bluetooth_suffix_is_stable_and_blank_addresses_have_none():
    """Addresses normalize for the stable suffix and blank addresses are ignored."""
    assert AlexaClient._bluetooth_suffix({"address": " aa:bb "}) == (
        AlexaClient._bluetooth_suffix({"address": "AA:BB"})
    )
    assert AlexaClient._bluetooth_suffix({"address": "  "}) is None
    assert AlexaClient._bluetooth_suffix({}) is None


def test_duplicate_bluetooth_names_have_distinct_source_labels():
    client = _client(source="Phone #1", connected=True)
    client.source_list = [LOCAL_SPEAKER, "Phone #1", "Phone #2"]
    select = _select(client)
    switch = _switch(client)

    assert select.options == ["Phone #1", "Phone #2"]
    assert select.current_option == "Phone #1"
    assert select.extra_state_attributes["paired_devices"] == [
        "Phone #1",
        "Phone #2",
    ]
    assert switch.extra_state_attributes["connected_device"] == "Phone #1"


def test_real_client_entities_wait_for_confirmed_source():
    login = _login()
    client = AlexaClient(None, login)
    client._available = True
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            },
            {
                "friendlyName": "Tablet",
                "address": "CC:DD",
                "profiles": ["A2DP-SOURCE"],
                "connected": False,
            },
        ]
    }
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    select = _select(client)
    switch = _switch(client)

    client._source = "Tablet"
    assert select.current_option == "Phone"
    assert switch.extra_state_attributes["connected_device"] == "Phone"

    client._bluetooth_state["pairedDeviceList"][0]["connected"] = False
    client._bluetooth_state["pairedDeviceList"][1]["connected"] = True
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    assert select.current_option == "Tablet"
    assert switch.extra_state_attributes["connected_device"] == "Tablet"


@pytest.mark.parametrize("sink_first", [False, True])
def test_real_client_connected_sink_is_not_a_source_option(sink_first):
    login = _login()
    client = AlexaClient(None, login)
    client._available = True
    source = {
        "friendlyName": "Phone",
        "address": "AA:BB",
        "profiles": ["A2DP-SOURCE"],
        "connected": False,
    }
    sink = {
        "friendlyName": "Phone",
        "address": "CC:DD",
        "profiles": ["A2DP-SINK"],
        "connected": True,
    }
    client._bluetooth_state = {
        "pairedDeviceList": [sink, source] if sink_first else [source, sink]
    }
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    select = _select(client)
    switch = _switch(client)

    assert select.options == ["Phone"]
    assert select.current_option is None
    assert select.extra_state_attributes["connected_device"] is None
    assert switch.extra_state_attributes["connected_device"] is None
    sink_label = _bt_label("Phone", "CC:DD")
    assert client._get_connected_bluetooth() == sink_label
    assert sorted(client._get_bluetooth_list()) == ["Phone", sink_label]


def test_duplicate_names_from_real_client_reach_select_and_switch():
    login = _login()
    client = AlexaClient(None, login)
    client._available = True
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": False,
            },
            {
                "friendlyName": "Phone",
                "address": "CC:DD",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            },
        ]
    }
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    select = _select(client)
    switch = _switch(client)

    aa_label = _bt_label("Phone", "AA:BB")
    cc_label = _bt_label("Phone", "CC:DD")
    assert select.options == [aa_label, cc_label]
    assert select.current_option == cc_label
    assert switch.extra_state_attributes["connected_device"] == cc_label


def test_duplicate_source_labels_do_not_expose_hardware_addresses():
    """Duplicate source labels stay distinct without publishing addresses."""
    login = _login()
    client = AlexaClient(None, login)
    client._available = True
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": False,
            },
            {
                "friendlyName": "Phone",
                "address": "CC:DD",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            },
        ]
    }
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    client._connected_bluetooth = client._get_connected_bluetooth()
    client._bluetooth_list = client._get_bluetooth_list()
    select = _select(client)
    switch = _switch(client)

    aa_label = _bt_label("Phone", "AA:BB")
    cc_label = _bt_label("Phone", "CC:DD")
    assert select.options == [aa_label, cc_label]
    assert select.current_option == cc_label
    assert switch.extra_state_attributes["connected_device"] == cc_label
    exposed = repr(
        [
            select.options,
            select.extra_state_attributes,
            switch.extra_state_attributes,
            client.source,
            client._connected_bluetooth,
            client._bluetooth_list,
        ]
    )
    for address in ("AA:BB", "CC:DD"):
        assert address not in exposed


@pytest.mark.asyncio
async def test_select_added_to_hass_subscribes_and_cleans_up():
    entity = _select(_client())
    unsub = MagicMock()
    with (
        patch.object(
            select_platform, "async_dispatcher_connect", return_value=unsub
        ) as connect,
        patch.object(
            select_platform.SelectEntity,
            "async_added_to_hass",
            new_callable=AsyncMock,
        ),
    ):
        await entity.async_added_to_hass()

    assert connect.call_args.args[0] is entity.hass
    assert connect.call_args.args[1] == SIGNAL
    assert connect.call_args.args[2] == entity._handle_event
    unsub.assert_not_called()
    entity._call_on_remove_callbacks()
    unsub.assert_called_once()


def test_select_event_filter_schedules_only_media_events():
    entity = _select(_client())
    entity.schedule_update_ha_state.reset_mock()

    entity._handle_event({"notifications_refreshed": True})
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": "OTHER"}})
    entity.schedule_update_ha_state.assert_not_called()

    entity._handle_event(
        {"player_state": {"dopplerId": {"deviceSerialNumber": SERIAL}}}
    )
    entity.schedule_update_ha_state.assert_called_once()

    entity.schedule_update_ha_state.reset_mock()
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})
    entity.schedule_update_ha_state.assert_called_once()


def test_select_event_before_entity_id_is_harmless():
    entity = _select(_client())
    entity.schedule_update_ha_state.side_effect = select_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


@pytest.mark.asyncio
async def test_switch_setup_registers_and_deduplicates(mock_hass, account):
    _add_echo(account)
    scheduled = []

    def callback(entities, _update_before_add):
        scheduled.extend(entities)

    assert await switch_platform.async_setup_entry(mock_hass, _entry(), callback)
    registered = account["entities"]["switch"][SERIAL]["bluetooth"]
    assert registered.unique_id == f"{SERIAL}_bluetooth"
    assert scheduled == [registered]

    assert await switch_platform.async_setup_entry(mock_hass, _entry(), callback)
    assert scheduled == [registered]


@pytest.mark.asyncio
async def test_switch_setup_skips_echo_without_bluetooth(mock_hass, account):
    _add_echo(account, capabilities=("MUSIC_SKILL",))
    scheduled = []

    await switch_platform.async_setup_entry(
        mock_hass, _entry(), lambda entities, _: scheduled.extend(entities)
    )

    assert not [
        entity for entity in scheduled if entity.unique_id.endswith("_bluetooth")
    ]


@pytest.mark.asyncio
async def test_select_setup_registers_and_deduplicates(mock_hass, account):
    _add_echo(account)
    scheduled = []

    def callback(entities, _update_before_add):
        scheduled.extend(entities)

    assert await select_platform.async_setup_entry(mock_hass, _entry(), callback)
    registered = [
        entity
        for entity in account["entities"]["select"]
        if entity.unique_id == f"{SERIAL}_bluetooth_source"
    ]
    assert len(registered) == 1
    assert scheduled == registered
    assert [entity.unique_id for entity in scheduled] == [f"{SERIAL}_bluetooth_source"]

    assert await select_platform.async_setup_entry(mock_hass, _entry(), callback)
    assert scheduled == registered
    assert (
        len(
            [
                entity
                for entity in account["entities"]["select"]
                if entity.unique_id == f"{SERIAL}_bluetooth_source"
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_select_setup_skips_echo_without_bluetooth(mock_hass, account):
    _add_echo(account, capabilities=("MUSIC_SKILL",))

    await select_platform.async_setup_entry(
        mock_hass, _entry(), lambda entities, _: None
    )

    assert account["entities"]["select"] == []


def test_entities_are_normal_controls_on_the_echo_device():
    client = _client()
    switch = _switch(client)
    select = _select(client)

    for entity, unique_id, translation_key in (
        (switch, f"{SERIAL}_bluetooth", "bluetooth"),
        (select, f"{SERIAL}_bluetooth_source", "bluetooth_source"),
    ):
        assert entity.unique_id == unique_id
        assert entity.translation_key == translation_key
        assert entity.has_entity_name is True
        assert entity.entity_category is None
        assert entity.device_info == {"identifiers": {("alexa_media", SERIAL)}}


@pytest.mark.asyncio
async def test_select_unload_removes_the_select(mock_hass, account):
    select = MagicMock()
    select.async_remove = AsyncMock()
    account["entities"]["select"] = [select]

    assert await select_platform.async_unload_entry(mock_hass, _entry())
    select.async_remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_switch_added_to_hass_subscribes_and_cleans_up():
    entity = _switch(_client())
    unsub = MagicMock()
    with (
        patch.object(
            switch_platform, "async_dispatcher_connect", return_value=unsub
        ) as connect,
        patch.object(
            switch_platform.SwitchDevice,
            "async_added_to_hass",
            new_callable=AsyncMock,
        ),
    ):
        await entity.async_added_to_hass()

    assert connect.call_args.args[0] is entity.hass
    assert connect.call_args.args[1] == SIGNAL
    assert connect.call_args.args[2] == entity._handle_event
    unsub.assert_not_called()
    entity._call_on_remove_callbacks()
    unsub.assert_called_once()


def test_switch_event_filter_schedules_only_media_events():
    entity = _switch(_client())
    entity.schedule_update_ha_state.reset_mock()

    entity._handle_event({"notifications_refreshed": True})
    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": "OTHER"}})
    entity.schedule_update_ha_state.assert_not_called()

    entity._handle_event(
        {"player_state": {"dopplerId": {"deviceSerialNumber": SERIAL}}}
    )
    entity.schedule_update_ha_state.assert_called_once()


def test_switch_event_before_entity_id_is_harmless():
    entity = _switch(_client())
    entity.schedule_update_ha_state.side_effect = switch_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


@pytest.mark.asyncio
async def test_media_player_reports_newly_connected_source_after_bluetooth_event():
    """A newly paired peer is the source once the list is updated first."""
    from custom_components.alexa_media.helpers import get_account
    from custom_components.alexa_media.media_player import AlexaClient

    hass = MagicMock()
    install_account(hass, EMAIL, {"entities": {"media_player": {}}})
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = AlexaClient(None, login)
    client.hass = hass
    client._device_serial_number = SERIAL
    client._device_name = "Kitchen Echo"
    client._available = True
    client._capabilities = ["PAIR_BT_SOURCE"]
    client._source_list = [LOCAL_SPEAKER, "Phone"]
    client._bluetooth_state = {"pairedDeviceList": []}
    client.schedule_update_ha_state = MagicMock()
    get_account(hass, EMAIL)["entities"]["media_player"][SERIAL] = client

    with patch.object(client, "_get_connected_bluetooth", return_value="Tablet"):
        await client._handle_event(
            {
                "bluetooth_change": {
                    "deviceSerialNumber": SERIAL,
                    "pairedDeviceList": [
                        {
                            "friendlyName": "Phone",
                            "connected": False,
                            "profiles": ["A2DP-SOURCE"],
                        },
                        {
                            "friendlyName": "Tablet",
                            "connected": True,
                            "profiles": ["A2DP-SOURCE"],
                        },
                    ],
                    "streamingState": "MUSIC",
                }
            }
        )

    assert client.source_list == [LOCAL_SPEAKER, "Phone", "Tablet"]
    assert client.source == "Tablet"
