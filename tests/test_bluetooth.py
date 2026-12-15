"""Tests for the per-Echo Bluetooth switch and source select."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import (
    select as select_platform,
    switch as switch_platform,
)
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


def _client(
    *, source="Local Speaker", connected=False, available=True, sync_connection=True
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
        source_list=["Local Speaker", "Phone", "Tablet"],
        _has_connected_bluetooth_source=connected,
        _connected_bluetooth=(
            source if connected and source != "Local Speaker" else None
        ),
        _sync_connection=sync_connection,
        schedule_update_ha_state=MagicMock(),
        async_update=AsyncMock(),
    )

    async def _select(selected):
        client.source = selected
        if not client._sync_connection:
            return
        client._has_connected_bluetooth_source = selected != "Local Speaker"
        client._connected_bluetooth = selected if selected != "Local Speaker" else None

    client.async_select_source = AsyncMock(side_effect=_select)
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


# ---------------------------------------------------------------------------
# Switch
# ---------------------------------------------------------------------------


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

    client.source = "Local Speaker"
    client._has_connected_bluetooth_source = False
    client._connected_bluetooth = None
    assert entity.is_on is False
    assert entity.icon == "mdi:bluetooth-off"
    assert entity.extra_state_attributes["connected_device"] is None


def test_switch_uses_the_connection_snapshot_for_a_newly_paired_source():
    client = _client(source="Local Speaker", connected=True)
    client._connected_bluetooth = "Phone"
    entity = _switch(client)

    assert entity.is_on is True
    assert entity.extra_state_attributes["connected_device"] == "Phone"


def test_switch_unavailable_with_the_echo():
    client = _client(available=False)
    entity = _switch(client)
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

    client.async_select_source.assert_awaited_once_with("Local Speaker")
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
        "Local Speaker",
    ]


@pytest.mark.asyncio
async def test_switch_connects_before_the_connection_snapshot_updates():
    client = _client(source="Phone", connected=True, sync_connection=False)
    client.source = "Local Speaker"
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
        "Local Speaker",
        "Local Speaker",
    ]


def test_switch_does_not_report_a_connected_peer_that_is_not_a_source():
    client = _client(source="Local Speaker", connected=True)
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
    client.source_list = ["Local Speaker"]
    entity = _switch(client)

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


# ---------------------------------------------------------------------------
# Select
# ---------------------------------------------------------------------------


def test_select_options_and_current_option_follow_the_player():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    assert entity.options == ["Phone", "Tablet"]
    assert entity.current_option == "Phone"
    assert entity.available is True

    client.source = "Tablet"
    client._connected_bluetooth = "Tablet"
    assert entity.current_option == "Tablet"

    client.source = "Local Speaker"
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
    client = _client(source="Local Speaker", connected=True)
    client._connected_bluetooth = "Phone"
    entity = _select(client)

    assert entity.available is True
    assert entity.current_option == "Phone"
    assert entity.extra_state_attributes["connected_device"] == "Phone"


def test_select_ignores_a_connected_peer_that_is_not_paired():
    client = _client(source="Local Speaker", connected=True)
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
async def test_select_unknown_option_raises():
    client = _client(source="Phone", connected=True)
    entity = _select(client)

    with pytest.raises(HomeAssistantError, match="Unknown Bluetooth source"):
        await entity.async_select_option("Missing")

    client.async_select_source.assert_not_awaited()
    entity.async_write_ha_state.assert_not_called()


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


def test_select_event_before_entity_id_is_harmless():
    entity = _select(_client())
    entity.schedule_update_ha_state.side_effect = select_platform.NoEntitySpecifiedError

    entity._handle_event({"bluetooth_change": {"deviceSerialNumber": SERIAL}})


# ---------------------------------------------------------------------------
# Setup, metadata and unload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switch_setup_registers_and_deduplicates(mock_hass, account):
    _add_echo(account)
    scheduled = []

    def callback(entities, _update_before_add):
        scheduled.extend(entities)

    assert await switch_platform.async_setup_entry(mock_hass, _entry(), callback)
    registered = account["entities"]["switch"][SERIAL]["bluetooth"]
    assert registered in scheduled
    assert registered.unique_id == f"{SERIAL}_bluetooth"

    count = len(scheduled)
    assert await switch_platform.async_setup_entry(mock_hass, _entry(), callback)
    assert len(scheduled) == count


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
    assert registered[0] in scheduled

    assert await select_platform.async_setup_entry(mock_hass, _entry(), callback)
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
    client._source_list = ["Local Speaker", "Phone"]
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

    assert client.source_list == ["Local Speaker", "Phone", "Tablet"]
    assert client.source == "Tablet"
