"""Edge-case tests for the smaller platforms, helpers and constants."""

import asyncio
from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexapyConnectionError
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
import pytest
from runtime_test_helpers import install_account, remove_account

from custom_components.alexa_media import (
    binary_sensor as binary_platform,
    button as button_platform,
    number as number_platform,
)
from custom_components.alexa_media.alarm_control_panel import AlexaAlarmControlPanel
from custom_components.alexa_media.amazon_kids import AmazonKidsState
from custom_components.alexa_media.aqm_led import resolve_endpoint_id
from custom_components.alexa_media.binary_sensor import AlexaContact, AmazonKidsSensor
from custom_components.alexa_media.button import AlexaRestartButton
from custom_components.alexa_media.connectivity import EchoConnectivityState
from custom_components.alexa_media.const import (
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONF_INCLUDE_DEVICES,
    DOMAIN,
)
from custom_components.alexa_media.coordinator import AlexaMediaCoordinator

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"


def _hass():
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    return hass


def _client(serial=SERIAL):
    login = MagicMock()
    login.email = EMAIL
    login.url = "amazon.com"
    client = MagicMock()
    client.unique_id = serial
    client.device_serial_number = serial
    client._login = login
    client.available = True
    client.name = "Kitchen Echo"
    client.device_name = "Kitchen Echo"
    return client


def _stateful_display(value):
    return SimpleNamespace(supports=lambda setting: setting == value)


async def test_binary_sensor_setup_requires_account():
    """Binary sensor setup raises when neither config nor discovery has email."""
    with pytest.raises(ConfigEntryNotReady):
        await binary_platform.async_setup_platform(MagicMock(), {}, MagicMock())


async def test_binary_sensor_setup_adds_extended_discovery_contact():
    """An extended discovery contact is created and tracked on the account."""
    hass = _hass()
    coordinator = MagicMock()
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {},
                "binary_sensor": [{"id": "contact-1", "name": "Back Door"}],
            },
            "entities": {
                "media_player": {},
                "binary_sensor": [],
            },
            "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
            "coordinator": coordinator,
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        },
    )
    callback = MagicMock()

    with patch.object(
        binary_platform, "add_devices", AsyncMock(return_value=True)
    ) as add:
        assert await binary_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )

    contacts = account["entities"]["binary_sensor"]
    assert len(contacts) == 1
    assert isinstance(contacts[0], AlexaContact)
    assert contacts[0].unique_id == "contact-1"
    assert contacts[0].device_name == "Back Door"
    assert add.await_args.args[1] == contacts
    assert add.await_args.args[2] is callback


async def test_binary_sensor_setup_adds_kids_sensor_for_echo():
    """A Kids-capable Echo with a media player gets a shared-state sensor."""
    hass = _hass()
    client = _client("echo")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "echo": {
                        "deviceFamily": "ECHO",
                        "deviceType": "echo-type",
                        "capabilities": [],
                    }
                },
                "binary_sensor": [],
            },
            "entities": {
                "media_player": {"echo": client},
                "binary_sensor": [],
            },
            "options": {},
            "coordinator": MagicMock(),
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        },
    )
    kids = MagicMock()
    kids.track = MagicMock()
    kids.async_start = AsyncMock()
    callback = MagicMock()

    with (
        patch.object(binary_platform, "async_get_state", return_value=kids),
        patch.object(
            binary_platform, "add_devices", AsyncMock(return_value=True)
        ) as add,
    ):
        assert await binary_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )

    kids.track.assert_called_once_with(client.device_serial_number, "echo-type")
    kids.async_start.assert_awaited_once()
    sensors = account["entities"]["binary_sensor"]
    assert len(sensors) == 1
    assert isinstance(sensors[0], AmazonKidsSensor)
    assert sensors[0] in add.await_args_list[-1].args[1]


async def test_binary_sensor_setup_refresh_skips_existing_contacts_and_kids():
    """A platform refresh does not recreate binary sensors already registered."""
    hass = _hass()
    client = _client("echo")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "echo": {
                        "deviceFamily": "ECHO",
                        "deviceType": "echo-type",
                        "capabilities": [],
                    }
                },
                "binary_sensor": [{"id": "contact-1", "name": "Back Door"}],
            },
            "entities": {"media_player": {"echo": client}, "binary_sensor": []},
            "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
            "coordinator": MagicMock(),
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        },
    )
    kids = MagicMock(track=MagicMock(), async_start=AsyncMock())
    callback = MagicMock()
    with (
        patch.object(binary_platform, "async_get_state", return_value=kids),
        patch.object(
            binary_platform, "add_devices", AsyncMock(return_value=True)
        ) as add,
    ):
        assert await binary_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        first = list(account["entities"]["binary_sensor"])
        current = account["connectivity_discovery_unsub"]
        assert await binary_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )

    assert account["entities"]["binary_sensor"] == first
    assert [type(entity) for entity in first] == [AlexaContact, AmazonKidsSensor]
    assert account["connectivity_discovery_unsub"] is not current
    assert add.await_args_list[-1].args[1] == []


async def test_binary_sensor_rejected_batches_are_not_cached():
    """Rejected contact and Kids batches remain retryable on later setups."""
    hass = _hass()
    client = _client("echo")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "echo": {
                        "deviceFamily": "ECHO",
                        "deviceType": "echo-type",
                        "capabilities": [],
                    }
                },
                "binary_sensor": [{"id": "contact-1", "name": "Back Door"}],
            },
            "entities": {"media_player": {"echo": client}, "binary_sensor": []},
            "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
            "coordinator": MagicMock(),
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        },
    )
    kids = MagicMock(track=MagicMock(), async_start=AsyncMock())
    callback = MagicMock()
    with (
        patch.object(binary_platform, "async_get_state", return_value=kids),
        patch.object(
            binary_platform,
            "add_devices",
            AsyncMock(side_effect=[False, True, True]),
        ) as add,
    ):
        assert (
            await binary_platform.async_setup_platform(hass, {"email": EMAIL}, callback)
            is False
        )
        assert [type(entity) for entity in account["entities"]["binary_sensor"]] == [
            AmazonKidsSensor
        ]
        assert (
            await binary_platform.async_setup_platform(hass, {"email": EMAIL}, callback)
            is True
        )
    assert [type(entity) for entity in account["entities"]["binary_sensor"]] == [
        AmazonKidsSensor,
        AlexaContact,
    ]
    assert add.await_count == 3


async def test_binary_sensor_rejected_kids_batch_is_not_cached():
    """A rejected Kids sensor batch is retried without caching rejected entities."""
    hass = _hass()
    client = _client("echo")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "echo": {
                        "deviceFamily": "ECHO",
                        "deviceType": "echo-type",
                        "capabilities": [],
                    }
                },
                "binary_sensor": [],
            },
            "entities": {"media_player": {"echo": client}, "binary_sensor": []},
            "options": {},
            "coordinator": MagicMock(),
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        },
    )
    kids = MagicMock(track=MagicMock(), async_start=AsyncMock())
    callback = MagicMock()
    with (
        patch.object(binary_platform, "async_get_state", return_value=kids),
        patch.object(
            binary_platform,
            "add_devices",
            AsyncMock(side_effect=[True, False, True, True]),
        ) as add,
    ):
        assert (
            await binary_platform.async_setup_platform(hass, {"email": EMAIL}, callback)
            is False
        )
        assert account["entities"]["binary_sensor"] == []
        assert (
            await binary_platform.async_setup_platform(hass, {"email": EMAIL}, callback)
            is True
        )
    assert [type(entity) for entity in account["entities"]["binary_sensor"]] == [
        AmazonKidsSensor
    ]
    assert add.await_args_list[-1].args[1] == account["entities"]["binary_sensor"]


async def test_binary_sensor_setup_entry_delegates_to_platform():
    """The config entry setup passes the merged config to platform setup."""
    hass = MagicMock()
    entry = SimpleNamespace(
        data={"email": EMAIL, CONF_INCLUDE_DEVICES: ["From data"]},
        options={CONF_INCLUDE_DEVICES: ["From options"]},
    )
    add = MagicMock()

    with patch.object(
        binary_platform, "async_setup_platform", AsyncMock(return_value=True)
    ) as setup:
        assert await binary_platform.async_setup_entry(hass, entry, add)

    setup.assert_awaited_once_with(
        hass,
        {"email": EMAIL, CONF_INCLUDE_DEVICES: ["From options"]},
        add,
        discovery_info=None,
    )


def test_contact_sensor_properties_and_state():
    """Contact sensors expose their door state and assumption flags."""
    coordinator = MagicMock()
    contact = AlexaContact(coordinator, {"id": "contact-1", "name": "Back Door"})
    assert contact.device_name == "Back Door"
    assert contact.unique_id == "contact-1"
    assert contact.device_info == {
        "identifiers": {("alexa_media", "contact-1")},
        "name": "Back Door",
    }

    coordinator.data = None
    assert contact.is_on is None
    assert contact.assumed_state is True

    coordinator.data = {}
    assert contact.assumed_state is True

    coordinator.data = {"other": []}
    assert contact.assumed_state is True

    coordinator.data = {"contact-1": []}
    assert contact.is_on is None
    assert contact.assumed_state is False

    coordinator.data = {
        "contact-1": [
            {
                "namespace": "Alexa.ContactSensor",
                "name": "detectionState",
                "value": "DETECTED",
            }
        ]
    }
    assert contact.is_on is True

    coordinator.data["contact-1"][0]["value"] = "NOT_DETECTED"
    assert contact.is_on is False


def test_amazon_kids_sensor_reads_shared_state():
    """The Kids binary sensor follows the shared cached child-mode flag."""
    login = MagicMock(email=EMAIL)
    kids = AmazonKidsState(MagicMock(), login)
    client = SimpleNamespace(device_serial_number=SERIAL, unique_id="scoped-id")
    sensor = AmazonKidsSensor(kids, client)

    assert sensor.is_on is None
    assert sensor.available is False
    assert sensor.unique_id == "scoped-id_amazon_kids"
    assert sensor.device_info == {
        "identifiers": {("alexa_media", "scoped-id")},
    }

    kids.devices[SERIAL] = {"kids": True, "child": "kid", "last_child": "kid"}
    assert sensor.is_on is True
    assert sensor.available is True

    kids.devices[SERIAL]["kids"] = False
    assert sensor.is_on is False
    assert sensor.available is True


async def test_amazon_kids_sensor_listener_updates_and_unsubscribes():
    """The Kids sensor writes state on updates and removes its listener."""
    login = MagicMock(email=EMAIL)
    kids = AmazonKidsState(MagicMock(), login)
    client = SimpleNamespace(device_serial_number=SERIAL, unique_id="scoped-id")
    sensor = AmazonKidsSensor(kids, client)
    removed = []
    sensor.async_on_remove = MagicMock(side_effect=removed.append)
    sensor.async_write_ha_state = MagicMock()

    await sensor.async_added_to_hass()
    assert len(kids._listeners) == 1

    kids._async_notify()
    sensor.async_write_ha_state.assert_called_once()

    removed[0]()
    kids._async_notify()
    sensor.async_write_ha_state.assert_called_once()
    assert kids._listeners == []


async def test_number_setup_requires_account():
    """Number setup raises when no account email is available."""
    with pytest.raises(ConfigEntryNotReady):
        await number_platform.async_setup_platform(MagicMock(), {}, MagicMock())


async def test_number_setup_survives_display_probe_exception():
    """A failing display probe leaves the notification volume available."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client()
    client._login = login
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    SERIAL: {
                        "serialNumber": SERIAL,
                        "deviceAccountId": "acct",
                        "notification_volume": 35,
                        "capabilities": [],
                    }
                },
                "number": {SERIAL: {"notification_volume": True}},
            },
            "entities": {"media_player": {SERIAL: client}, "number": {}},
            "options": {},
            "login_obj": login,
        },
    )
    callback = MagicMock()

    with (
        patch.object(
            number_platform,
            "async_get_display_state",
            AsyncMock(side_effect=RuntimeError("probe failed")),
        ),
        patch.object(
            number_platform,
            "can_probe_display",
            side_effect=lambda device: True,
        ),
    ):
        assert await number_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        await account["display_registration_number"]

    assert list(account["entities"]["number"]) == [SERIAL]
    added = [entity for call in callback.call_args_list for entity in call.args[0]]
    assert [entity.unique_id for entity in added] == [f"{SERIAL}_notification_volume"]
    added[0].hass = hass
    assert added[0].available is True
    assert added[0].native_value == 35


async def test_number_probe_cancellation_skips_device_and_adds_other():
    """A cancelled brightness probe does not block another display's entity."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    clients = {"A": _client("A"), "B": _client("B")}
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "capabilities": [],
                    },
                    "B": {
                        "serialNumber": "B",
                        "deviceAccountId": "acct-B",
                        "capabilities": [],
                    },
                },
                "number": {},
            },
            "entities": {"media_player": clients, "number": {}},
            "options": {},
            "login_obj": login,
        },
    )
    display_state = _stateful_display("brightness")
    brightness_entity = SimpleNamespace(
        unique_id="B_display_brightness", name="Brightness"
    )

    async def probe(_hass, _account, _login, device, _client):
        if device["serialNumber"] == "A":
            raise asyncio.CancelledError()
        return display_state

    callback = MagicMock()
    with (
        patch.object(number_platform, "async_get_display_state", probe),
        patch.object(number_platform, "can_probe_display", return_value=True),
        patch.object(
            number_platform,
            "AlexaDisplayBrightness",
            side_effect=lambda _state: brightness_entity,
        ),
    ):
        assert await number_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        await account["display_registration_number"]

    registered = account["entities"]["number"]["B_display_brightness"]
    assert registered is brightness_entity
    assert "A_display_brightness" not in account["entities"]["number"]
    callback.assert_called_once_with([registered], False)


async def test_number_late_registration_dropped_after_account_removal():
    """A display state probed after account removal creates no brightness entity."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client("A")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "capabilities": [],
                    }
                },
                "number": {},
            },
            "entities": {"media_player": {"A": client}, "number": {}},
            "options": {},
            "login_obj": login,
        },
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_display(*_args, **_kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(
            client=client, supports=lambda setting: setting == "brightness"
        )

    callback = MagicMock()
    with (
        patch.object(number_platform, "async_get_display_state", slow_display),
        patch.object(number_platform, "can_probe_display", return_value=True),
    ):
        assert await number_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        task = account["display_registration_number"]
        await asyncio.wait_for(started.wait(), timeout=1)
        remove_account(hass, EMAIL)
        release.set()
        await asyncio.wait_for(task, timeout=1)

    assert "A_display_brightness" not in account["entities"]["number"]
    callback.assert_not_called()


async def test_number_late_registration_adds_brightness_for_current_account():
    """The same probe result submits a brightness entity when the account is current."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = _client("A")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "capabilities": [],
                    }
                },
                "number": {},
            },
            "entities": {"media_player": {"A": client}, "number": {}},
            "options": {},
            "login_obj": login,
        },
    )
    display_state = SimpleNamespace(
        client=client, supports=lambda setting: setting == "brightness"
    )
    callback = MagicMock()
    with (
        patch.object(
            number_platform,
            "async_get_display_state",
            AsyncMock(return_value=display_state),
        ) as get_display,
        patch.object(number_platform, "can_probe_display", return_value=True),
    ):
        assert await number_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        await asyncio.wait_for(account["display_registration_number"], timeout=1)

    get_display.assert_awaited_once_with(
        hass,
        account,
        login,
        account["devices"]["media_player"]["A"],
        client,
    )
    assert "A_display_brightness" in account["entities"]["number"]
    added = [entity for call in callback.call_args_list for entity in call.args[0]]
    assert [entity.unique_id for entity in added] == ["A_display_brightness"]


async def test_number_display_add_exhausts_attempts_and_logs_warning(caplog):
    """A permanently rejected brightness add stops and warns after its attempts."""
    hass = _hass()
    login = MagicMock(email=EMAIL, url="amazon.com")
    account = install_account(
        hass,
        EMAIL,
        {
            "devices": {
                "media_player": {
                    "A": {
                        "serialNumber": "A",
                        "deviceAccountId": "acct-A",
                        "capabilities": [],
                    }
                },
                "number": {},
            },
            "entities": {"media_player": {"A": _client("A")}, "number": {}},
            "options": {},
            "login_obj": login,
        },
    )

    brightness_attempts = []

    async def reject_brightness(_account, entities, _callback, *_args):
        if any(
            type(entity).__name__ == "AlexaDisplayBrightness" for entity in entities
        ):
            brightness_attempts.append(True)
        return not entities

    display_state = SimpleNamespace(
        client=SimpleNamespace(unique_id="A"),
        supports=lambda _setting: True,
    )
    with (
        caplog.at_level(logging.WARNING, logger=number_platform.__name__),
        patch.object(
            number_platform,
            "async_get_display_state",
            AsyncMock(return_value=display_state),
        ),
        patch.object(number_platform, "can_probe_display", return_value=True),
        patch.object(number_platform, "DISPLAY_REGISTRATION_ATTEMPTS", 2),
        patch.object(number_platform, "DISPLAY_REGISTRATION_RETRY_DELAY", 0),
        patch.object(
            number_platform,
            "add_devices",
            AsyncMock(side_effect=reject_brightness),
        ) as add_devices,
    ):
        assert await number_platform.async_setup_platform(
            hass, {"email": EMAIL}, MagicMock()
        )
        await account["display_registration_number"]

    assert len(brightness_attempts) == 2
    assert "Unable to add display brightness after 2 attempts" in caplog.text
    assert account["entities"]["number"] == {}


async def test_number_unload_removes_all_numbers():
    """Unloading the number platform removes every registered number."""
    hass = _hass()
    number = MagicMock()
    number.async_remove = AsyncMock()
    install_account(
        hass,
        EMAIL,
        {"entities": {"number": {SERIAL: number}}},
    )
    entry = SimpleNamespace(data={"email": EMAIL}, runtime_data=None, options={})

    assert await number_platform.async_unload_entry(hass, entry)
    number.async_remove.assert_awaited_once()


def test_alarm_panel_device_info_metadata():
    """The alarm panel exposes its Guard identity and manufacturer."""
    panel = AlexaAlarmControlPanel(
        MagicMock(email=EMAIL),
        MagicMock(),
        {"appliance_id": "prefix_middle_12345", "id": "guard-1"},
        {},
    )
    assert panel.device_info == {
        "identifiers": {(DOMAIN, "guard-1")},
        "name": "Alexa Guard 12345",
        "manufacturer": "Amazon",
    }


async def test_button_setup_requires_account():
    """Button setup raises when no account email is available."""
    with pytest.raises(ConfigEntryNotReady):
        await button_platform.async_setup_platform(MagicMock(), {}, MagicMock())


def test_restart_button_available_and_client_state_update():
    """Restart button availability follows its client and writes on events."""
    client = MagicMock()
    client.available = True
    client.unique_id = SERIAL
    button = AlexaRestartButton(client, {"deviceType": "A3S5BH2HU6VAYF"})

    assert button.available is True
    client.available = False
    assert button.available is False

    button.async_write_ha_state = MagicMock()
    button._handle_client_state({"availability_update": True})
    button.async_write_ha_state.assert_called_once()


async def test_button_setup_entry_delegates_to_platform():
    """The config entry setup passes the merged config to platform setup."""
    hass = MagicMock()
    entry = SimpleNamespace(
        data={"email": EMAIL, CONF_INCLUDE_DEVICES: ["From data"]},
        options={CONF_INCLUDE_DEVICES: ["From options"]},
    )
    add = MagicMock()

    with patch.object(
        button_platform, "async_setup_platform", AsyncMock(return_value=True)
    ) as setup:
        assert await button_platform.async_setup_entry(hass, entry, add)

    setup.assert_awaited_once_with(
        hass,
        {"email": EMAIL, CONF_INCLUDE_DEVICES: ["From options"]},
        add,
        discovery_info=None,
    )


async def test_restart_button_connection_error_raises_home_assistant_error():
    """A transport failure while restarting is surfaced as a HA error."""
    client = _client()
    client.check_login_changes = MagicMock()
    button = AlexaRestartButton(client, {"deviceType": "A3S5BH2HU6VAYF"})
    button.hass = MagicMock()

    with patch.object(
        button_platform,
        "async_restart_device",
        AsyncMock(side_effect=AlexapyConnectionError("offline")),
    ) as restart:
        with pytest.raises(HomeAssistantError, match="Unable to restart Kitchen Echo"):
            await button.async_press()

    client.check_login_changes.assert_called_once()
    restart.assert_awaited_once_with(client._login, "A3S5BH2HU6VAYF", SERIAL)


async def test_coordinator_http2_interval_updates_and_logs_on_change(hass, caplog):
    """Changing HTTP2 status updates polling interval and logs once per change."""
    coordinator = AlexaMediaCoordinator(
        hass, None, update_method=AsyncMock(), scan_interval=60
    )
    assert coordinator.update_interval == timedelta(seconds=60)

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.alexa_media.coordinator"
    ):
        coordinator.set_http2_status(True)
    assert coordinator.update_interval == timedelta(seconds=600)
    assert "Updated polling interval" in caplog.text

    caplog.clear()
    with caplog.at_level(
        logging.DEBUG, logger="custom_components.alexa_media.coordinator"
    ):
        coordinator.set_http2_status(True)
    assert "Updated polling interval" not in caplog.text

    coordinator.set_http2_status(False)
    assert coordinator.update_interval == timedelta(seconds=60)

    coordinator.echo_connectivity = EchoConnectivityState()
    listener = MagicMock()
    coordinator.echo_connectivity.add_listener(listener)
    coordinator.echo_connectivity.inventory(
        [{"serialNumber": "A", "online": True}],
        coordinator.echo_connectivity.generation,
    )
    listener.reset_mock()
    coordinator.last_update_success = True
    with patch(
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.async_update_listeners"
    ):
        coordinator.async_update_listeners()
    listener.assert_called_once()
    assert coordinator.echo_connectivity.values == {"A": True}


async def test_aqm_endpoint_resolution_skips_malformed_items():
    """Non-dict endpoints are skipped while the matching endpoint is returned."""
    body = {
        "data": {
            "endpoints": {
                "items": [
                    "not-an-endpoint",
                    {"id": "endpoint", "legacyAppliance": {"entityId": "entity"}},
                ]
            }
        }
    }
    response = MagicMock(status=200, json=AsyncMock(return_value=body))
    with patch(
        "custom_components.alexa_media.aqm_led.AlexaAPI._static_request",
        AsyncMock(return_value=response),
    ):
        assert await resolve_endpoint_id(MagicMock(), "entity") == "endpoint"


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"endpoints": None}},
        {"data": {"endpoints": {"items": "invalid"}}},
        {"data": {"endpoints": []}},
    ],
)
async def test_aqm_endpoint_resolution_rejects_invalid_endpoint_list(body):
    """Malformed endpoint payloads fail with a clear Home Assistant error."""
    response = MagicMock(status=200, json=AsyncMock(return_value=body))
    with (
        patch(
            "custom_components.alexa_media.aqm_led.AlexaAPI._static_request",
            AsyncMock(return_value=response),
        ),
        pytest.raises(HomeAssistantError, match="invalid endpoint list"),
    ):
        await resolve_endpoint_id(MagicMock(), "entity")


def test_connectivity_inventory_ignores_devices_without_serial():
    """Inventory entries without a serial number are skipped safely."""
    state = EchoConnectivityState()
    state.inventory(
        [
            {},
            {"serialNumber": "", "online": True},
            {"serialNumber": "A", "online": True},
        ],
        state.generation,
    )

    assert state.values == {"A": True}


def test_contact_sensor_available_follows_coordinator():
    """AlexaContact.available reflects coordinator health and entity connectivity."""
    coordinator = MagicMock()
    coordinator.last_update_success = True
    contact = AlexaContact(coordinator, {"id": "contact-1", "name": "Back Door"})

    coordinator.data = {
        "contact-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    assert contact.available is True

    coordinator.data = {
        "contact-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "UNREACHABLE"},
            }
        ]
    }
    assert contact.available is False

    coordinator.data = {
        "contact-1": [
            {
                "namespace": "__alexa_media_polling_error__",
                "error": "DEVICE_OFFLINE",
            }
        ]
    }
    assert contact.available is False

    coordinator.data = {"contact-1": []}
    assert contact.available is False

    coordinator.data = {"other": []}
    assert contact.available is True

    coordinator.data = {
        "contact-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    coordinator.last_update_success = False
    assert contact.available is False
