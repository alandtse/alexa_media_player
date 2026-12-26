"""Edge-case tests for switch platform setup and entities."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    NoEntitySpecifiedError,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import slugify
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import hide_email, switch as switch_platform
from custom_components.alexa_media.amazon_kids import AmazonKidsState
from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.device_metadata import project_device_metadata
from custom_components.alexa_media.discovery_routing import discovery_routing
from custom_components.alexa_media.switch import (
    AlexaMediaSwitch,
    AmazonKidsSwitch,
    AscendingAlarmSwitch,
    DNDSwitch,
    ShuffleSwitch,
    SmartSwitch,
    async_setup_platform,
    async_unload_entry,
)

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"
SIGNAL = f"{DOMAIN}_{hide_email(EMAIL)}"[0:32]


def _hass():
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    return hass


def _client(serial=SERIAL, email=EMAIL, url="amazon.com"):
    login = MagicMock()
    login.email = email
    login.url = url
    client = MagicMock()
    # A second account scopes the client's unique_id to the serial and email.
    client.unique_id = slugify(f"{serial}_{email}")
    client.device_serial_number = serial
    client._login = login
    client.available = True
    client.assumed_state = False
    client.dnd_state = False
    client.shuffle = False
    client.repeat_state = False
    client.name = "Kitchen Echo"
    client.device_name = "Kitchen Echo"
    return client


def _kids_stub():
    return SimpleNamespace(
        track=MagicMock(),
        async_add_when_dashboard=AsyncMock(return_value=True),
        async_start=AsyncMock(),
    )


def _base_account(**overrides):
    account = {
        "devices": {
            "media_player": {},
            "switch": {},
            "smart_switch": [],
            "aiaqm": [],
        },
        "entities": {
            "media_player": {},
            "switch": {},
            "smart_switch": [],
            "amazon_kids_switch": [],
        },
        "options": {},
        "coordinator": MagicMock(),
        "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
    }
    account.update(overrides)
    return account


async def test_setup_missing_account_raises_not_ready():
    """Switch setup cannot proceed without an account email."""
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_platform(MagicMock(), {}, MagicMock())


async def test_setup_skips_air_quality_monitor_without_led_instance():
    """Only AQM devices that advertise a LED toggle become switches."""
    hass = _hass()
    account = install_account(
        hass,
        EMAIL,
        _base_account(
            devices={
                "media_player": {},
                "switch": {},
                "smart_switch": [],
                "aiaqm": [
                    {
                        "id": "aqm-no-led",
                        "name": "No LED",
                        "led_indicator_instance": None,
                        "device_serial": "S1",
                    },
                    {
                        "id": "aqm-led",
                        "name": "With LED",
                        "led_indicator_instance": "11",
                        "device_serial": "S2",
                    },
                ],
            }
        ),
    )
    callback = MagicMock()

    with patch.object(switch_platform, "async_get_state", return_value=_kids_stub()):
        assert await async_setup_platform(hass, {"email": EMAIL}, callback)

    added = [entity for call in callback.call_args_list for entity in call.args[0]]
    assert [entity.unique_id for entity in added] == ["aqm-led_led_indicator"]
    assert [entity.unique_id for entity in account["entities"]["smart_switch"]] == [
        "aqm-led_led_indicator"
    ]


async def test_setup_skips_kids_family_without_device_type():
    """A Kids-capable family without a device type is not tracked."""
    hass = _hass()
    client = _client(serial="echo")
    account = install_account(
        hass,
        EMAIL,
        _base_account(
            devices={
                "media_player": {
                    "echo": {"deviceFamily": "ECHO", "capabilities": []},
                },
                "switch": {},
                "smart_switch": [],
                "aiaqm": [],
            },
            entities={
                "media_player": {"echo": client},
                "switch": {},
                "smart_switch": [],
                "amazon_kids_switch": [],
            },
        ),
    )
    kids = _kids_stub()
    callback = MagicMock()

    with patch.object(switch_platform, "async_get_state", return_value=kids):
        assert await async_setup_platform(hass, {"email": EMAIL}, callback)

    kids.track.assert_not_called()
    kids.async_start.assert_not_awaited()
    assert account["entities"]["amazon_kids_switch"] == []


async def test_probe_skips_client_removed_before_background_probe_started():
    """A client removed after setup returns is safely skipped by the probe."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client(serial="A")
    account = install_account(
        hass,
        EMAIL,
        _base_account(
            devices={
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "deviceFamily": "ECHO_SHOW",
                        "capabilities": [],
                    }
                },
                "switch": {},
                "smart_switch": [],
                "aiaqm": [],
            },
            entities={
                "media_player": {"A": client},
                "switch": {},
                "smart_switch": [],
                "amazon_kids_switch": [],
            },
            login_obj=login,
        ),
    )
    callback = MagicMock()

    with (
        patch.object(switch_platform, "async_get_state", return_value=_kids_stub()),
        patch.object(switch_platform, "async_get_display_state", AsyncMock()) as probe,
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, callback)
        account["entities"]["media_player"].pop("A")
        await account["display_registration_switch"]

    probe.assert_not_awaited()
    callback.assert_not_called()
    assert account["entities"]["switch"]["A"] == {}


async def test_probe_cancellation_skips_device_and_adds_other_display():
    """A cancelled display probe is skipped without losing sibling switches."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    clients = {
        "A": _client(serial="A"),
        "B": _client(serial="B"),
    }
    account = install_account(
        hass,
        EMAIL,
        _base_account(
            devices={
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "deviceFamily": "ECHO_SHOW",
                        "capabilities": [],
                    },
                    "B": {
                        "serialNumber": "B",
                        "deviceAccountId": "acct-B",
                        "deviceFamily": "ECHO_SHOW",
                        "capabilities": [],
                    },
                },
                "switch": {},
                "smart_switch": [],
                "aiaqm": [],
            },
            entities={
                "media_player": clients,
                "switch": {},
                "smart_switch": [],
                "amazon_kids_switch": [],
            },
            login_obj=login,
        ),
    )
    display_state = SimpleNamespace(supports=lambda _setting: True)

    async def probe(_hass, _account, _login, device, _client):
        if device["serialNumber"] == "A":
            raise asyncio.CancelledError()
        return display_state

    def fake_switch(unique_id):
        return lambda _state: SimpleNamespace(
            unique_id=unique_id, name=unique_id, is_on=False
        )

    callback = MagicMock()
    with (
        patch.object(switch_platform, "async_get_state", return_value=_kids_stub()),
        patch.object(switch_platform, "async_get_display_state", probe),
        patch.object(
            switch_platform,
            "AlexaDisplayPowerSwitch",
            fake_switch("display_power"),
        ),
        patch.object(
            switch_platform,
            "AlexaAdaptiveBrightnessSwitch",
            fake_switch("adaptive_brightness"),
        ),
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, callback)
        await account["display_registration_switch"]

    added = [entity for call in callback.call_args_list for entity in call.args[0]]
    assert {entity.unique_id for entity in added} == {
        "display_power",
        "adaptive_brightness",
    }
    assert set(account["entities"]["switch"]["B"]) == {
        "display_power",
        "adaptive_brightness",
    }
    assert account["entities"]["switch"]["A"] == {}


async def test_unload_removes_amazon_kids_switches():
    """Unload removes every Amazon Kids switch from the account collection."""
    hass = _hass()
    kids_switch = MagicMock()
    kids_switch.async_remove = AsyncMock()
    install_account(
        hass,
        EMAIL,
        {
            "entities": {
                "switch": {},
                "amazon_kids_switch": [kids_switch],
            }
        },
    )
    entry = SimpleNamespace(data={"email": EMAIL}, runtime_data=None, options={})

    assert await async_unload_entry(hass, entry)
    kids_switch.async_remove.assert_awaited_once()


async def test_media_switch_added_to_hass_registers_only_when_enabled():
    """Disabled switches do not subscribe; enabled switches register their handler."""
    client = _client()
    switch = ShuffleSwitch(client)
    switch.hass = MagicMock()

    with (
        patch.object(switch_platform, "async_dispatcher_connect") as connect,
        patch.object(
            ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=False
        ),
    ):
        await switch.async_added_to_hass()
    connect.assert_not_called()

    unsubscribe = MagicMock()
    with (
        patch.object(
            switch_platform, "async_dispatcher_connect", return_value=unsubscribe
        ) as connect,
        patch.object(
            ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=True
        ),
    ):
        await switch.async_added_to_hass()
    connect.assert_called_once_with(switch.hass, SIGNAL, switch._handle_event)
    assert switch._listener is unsubscribe


def test_media_switch_handle_event_guards_and_queue_update():
    """Queue events update only the matching serial for an enabled switch."""
    client = _client()
    switch = ShuffleSwitch(client)
    switch.schedule_update_ha_state = MagicMock()

    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=False
    ):
        switch._handle_event(
            {"queue_state": {"dopplerId": {"deviceSerialNumber": SERIAL}}}
        )
    switch.schedule_update_ha_state.assert_not_called()

    with patch.object(
        ShuffleSwitch,
        "enabled",
        new_callable=PropertyMock,
        side_effect=AttributeError,
    ):
        switch._handle_event(
            {"queue_state": {"dopplerId": {"deviceSerialNumber": SERIAL}}}
        )
    switch.schedule_update_ha_state.assert_called_once()

    switch.schedule_update_ha_state.reset_mock()
    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=True
    ):
        switch._handle_event(
            {"queue_state": {"dopplerId": {"deviceSerialNumber": "OTHER"}}}
        )
    switch.schedule_update_ha_state.assert_not_called()

    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=True
    ):
        switch._handle_event(
            {"queue_state": {"dopplerId": {"deviceSerialNumber": SERIAL}}}
        )
    switch.schedule_update_ha_state.assert_called_once()


async def test_media_switch_set_guard_and_acknowledged_state():
    """A disabled switch ignores commands; a missing enabled attribute runs."""
    client = _client()
    switch = ShuffleSwitch(client)
    switch._attr_name = "Shuffle"
    switch.check_login_changes = MagicMock()
    switch.schedule_update_ha_state = MagicMock()
    switch.alexa_api = MagicMock()
    switch.alexa_api.shuffle = AsyncMock(return_value=True)

    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=False
    ):
        await switch.async_turn_on()
    switch.alexa_api.shuffle.assert_not_awaited()
    assert client.shuffle is False

    with patch.object(
        ShuffleSwitch,
        "enabled",
        new_callable=PropertyMock,
        side_effect=AttributeError,
    ):
        await switch.async_turn_on()
    switch.alexa_api.shuffle.assert_awaited_once_with(True)
    assert client.shuffle is True
    switch.schedule_update_ha_state.assert_called_once()


def test_media_switch_hidden_icon_and_base_icon():
    """Hidden tracks availability, and the base icon delegates to _icon."""
    client = _client()
    client.assumed_state = True
    switch = DNDSwitch(client)

    client.dnd_state = True
    assert switch.available is True
    assert switch.hidden is False
    assert switch.icon == "mdi:minus-circle"
    assert switch.assumed_state is True
    assert switch.device_class == "switch"
    assert switch.device_info == {"identifiers": {(DOMAIN, client.unique_id)}}

    client.dnd_state = False
    assert switch.icon == "mdi:minus-circle-off"

    client.dnd_state = None
    assert switch.available is False
    assert switch.hidden is True

    client.shuffle = True
    assert ShuffleSwitch(client).icon == "mdi:shuffle"
    client.shuffle = False
    assert ShuffleSwitch(client).icon == "mdi:shuffle-disabled"

    client.repeat_state = True
    assert switch_platform.RepeatSwitch(client).icon == "mdi:repeat"
    client.repeat_state = False
    assert switch_platform.RepeatSwitch(client).icon == "mdi:repeat-off"

    generic = AlexaMediaSwitch(client, "dnd_state", "set_dnd_state")
    generic._icon = MagicMock(return_value="mdi:custom")
    assert generic.icon == "mdi:custom"
    generic._icon.assert_called_once_with()


async def test_media_switch_removal_calls_listener():
    """Removing a media switch invokes its registered dispatcher listener."""
    switch = ShuffleSwitch(_client())
    switch._listener = MagicMock()

    await switch.async_will_remove_from_hass()

    switch._listener.assert_called_once_with()


async def test_media_switch_update_handles_guards_and_missing_entity():
    """Update returns when disabled, continues without enabled, and ignores race."""
    switch = ShuffleSwitch(_client())
    switch.check_login_changes = MagicMock()
    switch.schedule_update_ha_state = MagicMock()

    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=False
    ):
        await switch.async_update()
    switch.schedule_update_ha_state.assert_not_called()

    with patch.object(
        ShuffleSwitch,
        "enabled",
        new_callable=PropertyMock,
        side_effect=AttributeError,
    ):
        await switch.async_update()
    switch.schedule_update_ha_state.assert_called_once()

    switch.schedule_update_ha_state.reset_mock()
    switch.schedule_update_ha_state.side_effect = NoEntitySpecifiedError("race")
    with patch.object(
        ShuffleSwitch, "enabled", new_callable=PropertyMock, return_value=True
    ):
        await switch.async_update()
    switch.schedule_update_ha_state.assert_called_once()


def test_dnd_event_guards_and_state_change():
    """DND events are ignored when disabled and applied without enabled."""
    client = _client()
    switch = DNDSwitch(client)
    switch.schedule_update_ha_state = MagicMock()
    event = {
        "dnd_update": [
            {"deviceSerialNumber": SERIAL, "enabled": True},
        ]
    }

    with patch.object(
        DNDSwitch, "enabled", new_callable=PropertyMock, return_value=False
    ):
        switch._handle_event(event)
    assert client.dnd_state is False
    switch.schedule_update_ha_state.assert_not_called()

    with patch.object(
        DNDSwitch,
        "enabled",
        new_callable=PropertyMock,
        side_effect=AttributeError,
    ):
        switch._handle_event(event)
    assert client.dnd_state is True
    switch.schedule_update_ha_state.assert_called_once()


async def test_ascending_alarm_turn_on_calls_api():
    """Enabling ascending alarm sends the device details and updates state."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    device = {"deviceType": "A3S5BH2HU6VAYF", "ascending_alarm": False}
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {"media_player": {SERIAL: device}},
            "entities": {"media_player": {}, "switch": {}},
            "options": {},
            "login_obj": login,
        },
    )
    client = _client()
    client._login = login
    entity = AscendingAlarmSwitch(client)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    entity.check_login_changes = MagicMock()

    with patch.object(
        switch_platform.AlexaAPI,
        "set_ascending_alarm",
        AsyncMock(return_value=True),
    ) as set_alarm:
        await entity.async_turn_on()

    set_alarm.assert_awaited_once_with(login, SERIAL, "A3S5BH2HU6VAYF", True)
    assert account["devices"]["media_player"][SERIAL]["ascending_alarm"] is True
    entity.async_write_ha_state.assert_called_once()


def test_smart_switch_name_unique_id_and_assumed_state():
    """Smart switch identity and assumed state follow coordinator data."""
    coordinator = MagicMock()
    coordinator.data = None
    switch = SmartSwitch(
        coordinator, MagicMock(), {"id": "switch-1", "name": "Coffee Maker"}
    )

    assert switch.device_name == "Coffee Maker"
    assert switch.unique_id == "switch-1"
    assert switch.assumed_state is True

    coordinator.data = {}
    assert switch.assumed_state is True

    coordinator.data = {"other": []}
    assert switch.assumed_state is True

    coordinator.data = {"switch-1": []}
    assert switch.assumed_state is False


def test_smart_switch_is_on_uses_optimistic_state_when_unpolled():
    """Without a polled power value the requested state is used, else off."""
    coordinator = MagicMock()
    coordinator.data = None
    switch = SmartSwitch(
        coordinator, MagicMock(), {"id": "switch-1", "name": "Coffee Maker"}
    )

    switch._requested_power = True
    assert switch.is_on is True

    switch._requested_power = False
    assert switch.is_on is False

    switch._requested_power = None
    assert switch.is_on is False

    coordinator.data = {
        "switch-1": [
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "ON",
            }
        ]
    }
    switch._requested_power = False
    assert switch.is_on is True

    coordinator.data["switch-1"][0]["value"] = "OFF"
    switch._requested_power = True
    assert switch.is_on is False


def test_kids_switch_state_and_device_info():
    """Kids switch exposes cached state, availability and parent device."""
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client()
    kids = AmazonKidsState(MagicMock(), login)
    entity = AmazonKidsSwitch(kids, login, client, "echo")

    assert entity.entity_category == EntityCategory.CONFIG
    assert entity.is_on is None
    assert entity.available is False
    assert entity.unique_id == f"{client.unique_id}_amazon_kids_switch"
    assert entity.device_info == {
        "identifiers": {(DOMAIN, client.unique_id)},
    }

    kids.devices[SERIAL] = {"kids": True, "child": "kid-1", "last_child": "kid-1"}
    assert entity.is_on is True
    assert entity.available is True

    kids.devices[SERIAL] = {"kids": False, "child": None, "last_child": "kid-1"}
    assert entity.is_on is False
    assert entity.available is True


async def test_kids_switch_listener_updates_and_unsubscribes():
    """The switch writes state on shared Kids updates and removes its listener."""
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client()
    kids = AmazonKidsState(MagicMock(), login)
    entity = AmazonKidsSwitch(kids, login, client, "echo")
    removed = []
    entity.async_on_remove = MagicMock(side_effect=removed.append)
    entity.async_write_ha_state = MagicMock()

    await entity.async_added_to_hass()
    assert len(kids._listeners) == 1

    kids._async_notify()
    entity.async_write_ha_state.assert_called_once()

    removed[0]()
    kids._async_notify()
    entity.async_write_ha_state.assert_called_once()
    assert kids._listeners == []


async def test_kids_switch_turn_on_requires_child_and_calls_api():
    """Turn on fails without a child and otherwise enables child mode."""
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client()
    kids = AmazonKidsState(MagicMock(), login)
    entity = AmazonKidsSwitch(kids, login, client, "echo")
    entity.check_login_changes = MagicMock()
    kids.async_refresh = AsyncMock()

    with (
        patch.object(
            switch_platform.AlexaAPI,
            "enable_child_mode",
            AsyncMock(return_value=True),
        ) as enable,
        pytest.raises(HomeAssistantError, match="No Amazon Kids child profile"),
    ):
        await entity.async_turn_on()
    enable.assert_not_awaited()
    kids.async_refresh.assert_not_awaited()

    kids._set_children([{"directedId": "kid-1", "firstName": "Kid"}])
    with patch.object(
        switch_platform.AlexaAPI,
        "enable_child_mode",
        AsyncMock(return_value=True),
    ) as enable:
        await entity.async_turn_on()
    enable.assert_awaited_once_with(login, SERIAL, "echo", "kid-1")
    kids.async_refresh.assert_awaited_once()


async def test_kids_switch_turn_off_disables_and_refreshes():
    """Turn off disables child mode and refreshes the shared state."""
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client()
    kids = AmazonKidsState(MagicMock(), login)
    entity = AmazonKidsSwitch(kids, login, client, "echo")
    entity.check_login_changes = MagicMock()
    kids.async_refresh = AsyncMock()

    with patch.object(
        switch_platform.AlexaAPI,
        "disable_child_mode",
        AsyncMock(return_value=True),
    ) as disable:
        await entity.async_turn_off()

    disable.assert_awaited_once_with(login, SERIAL, "echo")
    kids.async_refresh.assert_awaited_once()


def test_smart_switch_available_follows_coordinator():
    """SmartSwitch.available reflects coordinator health and entity connectivity."""
    coordinator = MagicMock()
    coordinator.last_update_success = True
    switch = SmartSwitch(
        coordinator, MagicMock(), {"id": "switch-1", "name": "Coffee Maker"}
    )

    coordinator.data = {
        "switch-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    assert switch.available is True

    coordinator.data = {
        "switch-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "UNREACHABLE"},
            }
        ]
    }
    assert switch.available is False

    coordinator.data = {
        "switch-1": [
            {
                "namespace": "__alexa_media_polling_error__",
                "error": "DEVICE_OFFLINE",
            }
        ]
    }
    assert switch.available is False

    coordinator.data = {"switch-1": []}
    assert switch.available is False

    coordinator.data = {"other": []}
    assert switch.available is True

    coordinator.data = {
        "switch-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    coordinator.last_update_success = False
    assert switch.available is False


async def test_ascending_alarm_accepted_write_survives_failed_and_older_read():
    """A failed or pre-write poll cannot roll back an accepted switch command."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    device = {
        "serialNumber": SERIAL,
        "deviceType": "A3S5BH2HU6VAYF",
        "capabilities": ["ASCENDING_ALARM_VOLUME"],
    }
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {"media_player": {SERIAL: device}},
            "entities": {"media_player": {}, "switch": {}},
            "options": {},
            "login_obj": login,
        },
    )
    metadata = discovery_routing(account).device_metadata
    metadata.inventory(metadata.begin(), [device])
    rows = [{"deviceSerialNumber": SERIAL, "ascendingAlarmEnabled": True}]
    metadata.publish("ascending_alarm", metadata.begin(), rows)
    project_device_metadata(device, metadata, account["devices"])
    client = _client()
    client._login = login
    entity = AscendingAlarmSwitch(client)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    entity.check_login_changes = MagicMock()
    assert entity.is_on is True
    prewrite = metadata.begin()
    with patch.object(
        switch_platform.AlexaAPI, "set_ascending_alarm", AsyncMock(return_value=True)
    ):
        await entity.async_turn_off()
    assert entity.is_on is False
    for sequence, response in ((prewrite, rows), (metadata.begin(), None)):
        metadata.publish("ascending_alarm", sequence, response)
        project_device_metadata(device, metadata, account["devices"])
        assert entity.is_on is False
        assert entity.available
    metadata.publish("ascending_alarm", metadata.begin(), [])
    project_device_metadata(device, metadata, account["devices"])
    assert entity.is_on is None
    assert not entity.available


@pytest.mark.parametrize("accepted", [True, False])
async def test_dnd_accepted_write_survives_failed_and_older_read(accepted):
    """Retain the accepted value for coordinator and push-triggered reads."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    device = {"serialNumber": SERIAL}
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {"media_player": {SERIAL: device}, "switch": {}},
            "entities": {"media_player": {}, "switch": {}},
            "options": {},
            "login_obj": login,
        },
    )
    metadata = discovery_routing(account).device_metadata
    metadata.inventory(metadata.begin(), [device])
    rows = [{"deviceSerialNumber": SERIAL, "enabled": False}]
    metadata.publish("dnd", metadata.begin(), rows)
    client = _client()
    client._login = login
    entity = DNDSwitch(client)
    entity.hass = hass
    entity._attr_name = "DND"
    entity._attr_translation_key = None
    client.async_update = AsyncMock()
    entity.schedule_update_ha_state = MagicMock()
    entity.check_login_changes = MagicMock()
    entity.alexa_api.set_dnd_state = AsyncMock(return_value=accepted)
    before = metadata.begin()
    await entity.async_turn_on()
    assert client.dnd_state is accepted
    for sequence, response in ((before, rows), (metadata.begin(), None)):
        metadata.publish("dnd", sequence, response)
        project_device_metadata(device, metadata, account["devices"])
        assert device["dnd"] is accepted
        entity._handle_event({"dnd_update": metadata.accepted_rows("dnd")})
        assert entity.is_on is accepted
    metadata.publish("dnd", metadata.begin(), rows)
    project_device_metadata(device, metadata, account["devices"])
    entity._handle_event({"dnd_update": metadata.accepted_rows("dnd")})
    assert device["dnd"] is False
    assert entity.is_on is False
    assert entity.available
    metadata.inventory(metadata.begin(), [])
    assert metadata.read("dnd", SERIAL) is None
    assert metadata.accepted_rows("dnd") == []
