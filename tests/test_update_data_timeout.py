"""Tests that a get_devices timeout never prunes the device registry."""

import asyncio
from copy import deepcopy
from datetime import datetime
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import (
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_ALEXA_LISTS,
    CONF_INCLUDE_DEVICES,
    CONF_SCAN_INTERVAL,
    DATA_ALEXAMEDIA,
    DOMAIN,
)
from custom_components.alexa_media.repairs import async_refresh_stale_entities_issue

EMAIL = "test@example.com"
DEVICE_SERIAL = "G090XXXXXXXXXXXX"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


class FakeAlexaLogin:
    """Network-free stand-in for alexapy.AlexaLogin."""

    def __init__(self, url, email, **kwargs):
        self.url = url
        self.email = email
        self.status = {}
        self.stats = {"login_timestamp": datetime(1, 1, 1), "api_calls": 0}
        self._session = None
        self.session = MagicMock(closed=False)
        self.close_requested = False
        self.access_token = None
        self._headers = {}
        self.close = AsyncMock()
        self.save_cookiefile = AsyncMock()
        self.reset = AsyncMock()

    def _get_cookies_from_session(self):
        return {}

    async def load_cookie(self):
        """Report that no cookie is stored."""
        return None

    async def login(self, cookies=None, **kwargs):
        """Log in successfully."""
        self.status["login_successful"] = True


@pytest.fixture
def amazon_api():
    """Patch the Amazon login layer and every Alexa API call the first refresh makes."""
    devices = AsyncMock(return_value=[])

    async def fetch_devices(_login):
        return await devices(_login), True

    with (
        patch("custom_components.alexa_media.AlexaLogin", FakeAlexaLogin),
        patch(
            "custom_components.alexa_media.HTTP2EchoClient",
            MagicMock(return_value=MagicMock(async_run=AsyncMock())),
        ),
        patch.object(
            alexa_media, "_fetch_devices_from_api", AsyncMock(side_effect=fetch_devices)
        ),
        patch.object(AlexaAPI, "get_bluetooth", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_device_preferences", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_dnd_state", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_notification_states", AsyncMock(return_value=[])),
        patch.object(
            AlexaAPI, "get_ascending_alarm_states", AsyncMock(return_value=[])
        ),
        patch.object(AlexaAPI, "get_authentication", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_entity_state_gql", None, create=True),
        patch.object(
            AlexaAPI, "get_network_details", AsyncMock(return_value={})
        ) as network_details,
    ):
        yield devices, network_details


def _sample_echo_device():
    """Return a minimal Echo device payload from AlexaAPI.get_devices."""
    return {
        "serialNumber": DEVICE_SERIAL,
        "accountName": "Kitchen Echo",
        "capabilities": ["MUSIC_SKILL"],
        "deviceFamily": "ECHO",
        "deviceType": "A3RMGO6LYLH7YN",
        "softwareVersion": "1",
        "online": True,
        "auth_info": None,
    }


def _entry_with_registered_device(hass):
    """Add a config entry that already owns a device, as after a restart."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: "password",
            CONF_URL: "amazon.com",
            CONF_INCLUDE_DEVICES: "",
            CONF_EXCLUDE_DEVICES: "",
            CONF_SCAN_INTERVAL: 60,
        },
    )
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, DEVICE_SERIAL)},
        name="Kitchen Echo",
    )
    return entry, device


async def test_get_devices_timeout_keeps_registered_devices(hass, amazon_api):
    """A get_devices timeout must retry setup, not wipe the device registry."""
    devices, _ = amazon_api
    entry, device = _entry_with_registered_device(hass)
    devices.side_effect = asyncio.TimeoutError

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    devices.assert_awaited()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert dr.async_get(hass).async_get(device.id) is not None


async def test_invalid_device_fetch_keeps_devices_media_player_and_repairs(
    hass, amazon_api
):
    """An invalid device inventory keeps existing entries and pending repairs."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = [
        {
            "entityId": "light-1",
            "applianceId": "appliance-1",
            "friendlyName": "Hall Light",
            "modelName": "Smart Light",
            "manufacturerName": "Philips",
            "applianceTypes": ["LIGHT"],
            "capabilities": [],
        }
    ]
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    account = entry.runtime_data
    existing_client = MagicMock(hass=hass)
    existing_client.async_remove = AsyncMock()
    account["entities"]["media_player"][DEVICE_SERIAL] = existing_client
    registry = dr.async_get(hass)
    stale_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "STALE0000000001")},
        name="Stale Plug",
    )
    stale_entity = er.async_get(hass).async_get_or_create(
        "switch",
        DOMAIN,
        "stale-switch-id",
        config_entry=entry,
        suggested_object_id="stale_switch",
    )
    async_refresh_stale_entities_issue(hass, entry)
    issue_id = f"stale_entities_{entry.entry_id}"
    existing_issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert existing_issue is not None

    cached_device = {
        "serialNumber": "G090OTHER0000001",
        "accountName": "Other Echo",
        "capabilities": ["UNSUPPORTED"],
        "deviceFamily": "ECHO",
        "deviceType": "A3RMGO6LYLH7YN",
        "softwareVersion": "1",
        "online": True,
        "auth_info": None,
    }
    with (
        patch.object(
            alexa_media,
            "_fetch_devices_from_api",
            AsyncMock(return_value=(None, False)),
        ),
        patch.object(AlexaAPI, "devices", {EMAIL: [cached_device]}),
    ):
        account["new_devices"] = True
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()

    assert registry.async_get(echo_device.id) is not None
    assert registry.async_get(stale_device.id) is not None
    assert DEVICE_SERIAL in account["devices"]["media_player"]
    assert account["entities"]["media_player"].get(DEVICE_SERIAL) is existing_client
    existing_client.async_remove.assert_not_awaited()
    assert DEVICE_SERIAL not in account.get("retired_echo_serials", set())
    assert er.async_get(hass).async_get(stale_entity.entity_id) is not None
    current_issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert current_issue is not None
    assert current_issue.data["entity_unique_ids"] == (
        existing_issue.data["entity_unique_ids"]
    )


@pytest.mark.parametrize("network_response", [None, {}, []])
async def test_network_discovery_failure_keeps_registered_devices(
    hass, amazon_api, network_response
):
    """A failed/empty network discovery must keep non-media_player devices intact."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    aqm_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "AQMSERIAL0000001")},
        name="Kitchen Air Quality Monitor",
    )
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = network_response

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data["should_get_network"] is True
    registry = dr.async_get(hass)
    assert registry.async_get(echo_device.id) is not None
    assert registry.async_get(aqm_device.id) is not None


async def test_network_discovery_failure_preserves_existing_entities(hass, amazon_api):
    """Failed force-rediscovery must preserve existing entity discovery and state."""
    devices, network_details = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    aqm_appliance = {
        "entityId": "aqm-entity",
        "applianceId": "aqm-appliance",
        "friendlyName": "Kitchen Air Quality Monitor",
        "modelName": "AQM",
        "manufacturerName": "Amazon",
        "friendlyDescription": "Amazon Indoor Air Quality Monitor",
        "applianceTypes": ["AIR_QUALITY_MONITOR"],
        "alexaDeviceIdentifierList": [{"dmsDeviceSerialNumber": "AQMSERIAL0000001"}],
        "capabilities": [
            {
                "interfaceName": "Alexa.RangeController",
                "instance": "9",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                    "proactivelyReported": True,
                },
            }
        ],
    }
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = [aqm_appliance]

    first_entity_state = {"aqm-entity": [{"name": "rangeValue", "value": 85}]}
    retry_entity_state = {"aqm-entity": [{"name": "rangeValue", "value": 91}]}
    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.alexa_media.get_entity_data",
            AsyncMock(side_effect=[first_entity_state, retry_entity_state]),
        ) as mock_entity_data,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        account = entry.runtime_data
        assert account["should_get_network"] is False
        assert account["coordinator"].data == first_entity_state
        discovered_aiaqm = list(account["devices"]["aiaqm"])
        assert len(discovered_aiaqm) == 1

        # Simulate a later poll after force_network_discovery where get_devices_gql fails,
        # while an enabled sensor still monitors entity state.
        aqm_device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "AQMSERIAL0000001")},
            name="Kitchen Air Quality Monitor",
        )
        account["entities"]["sensor"]["AQMSERIAL0000001"] = {
            "Air_Quality": {
                "aqm-entity_voc": MagicMock(
                    enabled=True, alexa_entity_id="aqm-entity", device_info=None
                )
            }
        }
        account["should_get_network"] = True
        network_details.return_value = None
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()

    assert account["should_get_network"] is True
    assert account["devices"]["aiaqm"] == discovered_aiaqm
    assert dr.async_get(hass).async_get(aqm_device.id) is not None
    # Initial setup + monitored-entity fetch during retry; failed discovery must not call get_entity_data([]).
    assert mock_entity_data.await_count == 2
    assert mock_entity_data.await_args_list[1].args[1] == ["aqm-entity"]
    assert account["coordinator"].data == retry_entity_state


async def test_successful_discovery_prunes_stale_devices(hass, amazon_api):
    """Stale devices are still pruned when network discovery succeeds."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    stale_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "STALE0000000001")},
        name="Removed Smart Plug",
    )
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = [
        {
            "entityId": "light-1",
            "applianceId": "appliance-1",
            "friendlyName": "Hall Light",
            "modelName": "Smart Light",
            "manufacturerName": "Philips",
            "applianceTypes": ["LIGHT"],
            "capabilities": [],
        }
    ]

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data["should_get_network"] is False
    registry = dr.async_get(hass)
    assert registry.async_get(echo_device.id) is not None
    assert registry.async_get(stale_device.id) is None


async def test_discovery_pruning_preserves_unmirrored_inventory_devices(
    hass, amazon_api
):
    """Pruning keeps records for devices still present in Alexa inventory."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    registry = dr.async_get(hass)
    light_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "light-1")},
        name="Hall Light",
    )
    plug_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "plug-1")},
        name="Coffee Maker",
    )
    power_capability = [
        {
            "interfaceName": "Alexa.PowerController",
            "properties": {
                "retrievable": True,
                "supported": [{"name": "powerState"}],
            },
        }
    ]
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = [
        {
            "entityId": "light-1",
            "applianceId": "appliance-1",
            "friendlyName": "Hall Light",
            "modelName": "Smart Light",
            "manufacturerName": "Amazon",
            "connectedVia": DEVICE_SERIAL,
            "applianceTypes": ["LIGHT"],
            "capabilities": power_capability,
        },
        {
            "entityId": "plug-1",
            "applianceId": "appliance-2",
            "friendlyName": "Coffee Maker",
            "modelName": "Smart Plug",
            "manufacturerName": "Amazon",
            "connectedVia": DEVICE_SERIAL,
            "applianceTypes": ["SMARTPLUG"],
            "capabilities": power_capability,
        },
    ]

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    registry = dr.async_get(hass)
    assert registry.async_get(echo_device.id) is not None
    assert registry.async_get(light_device.id) is not None
    assert registry.async_get(plug_device.id) is not None


async def test_coordinator_refresh_prunes_echo_removed_from_account(hass, amazon_api):
    """A later refresh removes an Echo no longer returned by Amazon."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = [
        {
            "entityId": "light-1",
            "applianceId": "appliance-1",
            "friendlyName": "Hall Light",
            "modelName": "Smart Light",
            "manufacturerName": "Philips",
            "applianceTypes": ["LIGHT"],
            "capabilities": [],
        }
    ]
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = dr.async_get(hass)
    assert registry.async_get(echo_device.id) is not None
    stale_client = MagicMock(hass=MagicMock())
    stale_client.async_remove = AsyncMock()
    entry.runtime_data["entities"]["media_player"][DEVICE_SERIAL] = stale_client
    devices.return_value = []
    # Simulate the cached device list expiring before the next poll.
    entry.runtime_data["new_devices"] = True
    await entry.runtime_data["coordinator"].async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data["devices"]["media_player"] == {}
    assert entry.runtime_data["entities"]["media_player"] == {}
    stale_client.async_remove.assert_awaited_once()
    assert registry.async_get(echo_device.id) is None


async def test_removed_echo_rediscovered_without_reload(hass, amazon_api, caplog):
    """A pruned Echo and media player return after rediscovery without reload."""
    devices, network_details = amazon_api
    entry, echo_device = _entry_with_registered_device(hass)
    hass.config_entries.async_update_entry(
        entry, options={CONF_INCLUDE_ALEXA_LISTS: False}
    )
    sample = _sample_echo_device()
    sample.update(
        {
            "appDeviceList": [],
            "deviceOwnerCustomerId": "CUSTOMER",
            "clusterMembers": [],
            "parentClusters": [],
            "capabilities": ["TIMERS_AND_ALARMS"],
            "auth_info": {
                "authenticated": True,
                "canAccessPrimeMusicContent": True,
                "customerEmail": EMAIL,
                "customerId": "CUSTOMER",
                "customerName": "Test",
            },
        }
    )
    devices.return_value = [sample]
    network_details.return_value = [
        {
            "entityId": "light-1",
            "applianceId": "appliance-1",
            "friendlyName": "Hall Light",
            "modelName": "Smart Light",
            "manufacturerName": "Philips",
            "applianceTypes": ["LIGHT"],
            "capabilities": [],
        }
    ]
    with (
        patch(
            "custom_components.alexa_media.media_player.create_www_directory",
            AsyncMock(),
        ),
        patch.object(
            AlexaAPI,
            "get_authentication",
            AsyncMock(return_value=sample["auth_info"]),
        ),
        patch(
            "custom_components.alexa_media.media_player.AlexaClient._api_get_state",
            AsyncMock(return_value={"playerInfo": {"state": "IDLE"}}),
        ),
        patch(
            "custom_components.alexa_media.media_player.DEPENDENT_ALEXA_COMPONENTS",
            [],
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_registry = er.async_get(hass)
        entity_id = entity_registry.async_get_entity_id(
            "media_player", DOMAIN, DEVICE_SERIAL
        )
        assert entity_id is not None
        assert hass.states.get(entity_id) is not None

        account = entry.runtime_data
        assert account["entities"]["sensor"][DEVICE_SERIAL]
        devices.return_value = []
        account["new_devices"] = True
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()
        assert dr.async_get(hass).async_get(echo_device.id) is None
        assert DEVICE_SERIAL not in account["entities"]["media_player"]
        assert DEVICE_SERIAL not in account["entities"]["sensor"]
        devices.return_value = [sample]
        account["new_devices"] = True
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()
        assert (
            dr.async_get(hass).async_get_device(identifiers={(DOMAIN, DEVICE_SERIAL)})
            is not None
        )
        assert DEVICE_SERIAL in account["entities"]["media_player"]
        restored_sensors = account["entities"]["sensor"][DEVICE_SERIAL]
        assert set(restored_sensors) == {"Alarm", "Timer"}
        assert all(sensor.hass is hass for sensor in restored_sensors.values())

        devices.return_value = []
        account["new_devices"] = True
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()
        assert DEVICE_SERIAL not in account["entities"]["media_player"]
        assert DEVICE_SERIAL not in account["entities"]["sensor"]

        devices.return_value = [sample]
        with (
            patch(
                "custom_components.alexa_media.media_player.async_refresh_media_players",
                AsyncMock(return_value=False),
            ),
            caplog.at_level(logging.WARNING),
        ):
            account["new_devices"] = True
            await account["coordinator"].async_refresh()
            await hass.async_block_till_done()
        assert "Unable to refresh forwarded media players" in caplog.text
        assert DEVICE_SERIAL not in account["entities"]["media_player"]
        assert DEVICE_SERIAL not in account["entities"]["sensor"]

        account["new_devices"] = True
        await account["coordinator"].async_refresh()
        await hass.async_block_till_done()
        assert DEVICE_SERIAL in account["entities"]["media_player"]
        assert DEVICE_SERIAL in account["entities"]["sensor"]
    restored_device = dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, DEVICE_SERIAL)}
    )
    assert restored_device is not None
    restored_entity_id = er.async_get(hass).async_get_entity_id(
        "media_player", DOMAIN, DEVICE_SERIAL
    )
    assert restored_entity_id is not None
    assert hass.states.get(restored_entity_id).state != "unavailable"


async def test_failed_network_discovery_does_not_report_stale_entities(
    hass, amazon_api
):
    """Incomplete discovery must not flag previously valid entities as stale."""
    devices, network_details = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    stale_entity = er.async_get(hass).async_get_or_create(
        "switch",
        DOMAIN,
        "stale-entity-id",
        config_entry=entry,
        suggested_object_id="stale_entity",
    )
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = None
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data["should_get_network"] is True
    async_refresh_stale_entities_issue(hass, entry)
    issue_id = f"stale_entities_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert er.async_get(hass).async_get(stale_entity.entity_id) is not None


@pytest.fixture
def aqm_endpoint():
    """Return an AQM discovery row with an explicit GraphQL ID."""
    return {
        "id": "aqm-endpoint",
        "legacyAppliance": {
            "entityId": "aqm-entity",
            "applianceId": "aqm-appliance",
            "friendlyName": "Kitchen Air Quality Monitor",
            "modelName": "AQM",
            "manufacturerName": "Amazon",
            "friendlyDescription": "Amazon Indoor Air Quality Monitor",
            "applianceTypes": ["AIR_QUALITY_MONITOR"],
            "alexaDeviceIdentifierList": [
                {"dmsDeviceSerialNumber": "AQMSERIAL0000001"}
            ],
            "capabilities": [
                {
                    "interfaceName": "Alexa.RangeController",
                    "instance": "9",
                    "properties": {
                        "supported": [{"name": "rangeValue"}],
                        "retrievable": True,
                        "proactivelyReported": True,
                    },
                }
            ],
        },
    }


@pytest.mark.parametrize("auth_interruption", [False, True])
async def test_graphql_snapshot_survives_failed_rediscovery(
    hass, amazon_api, auth_interruption, aqm_endpoint
):
    """Use the same account snapshot for initial and subsequent sensor polling."""
    devices, network_details = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    discovery = AsyncMock(side_effect=[[aqm_endpoint], None])
    first_state = {
        "namespace": "Alexa.TemperatureSensor",
        "name": "temperature",
        "value": {"value": 21, "scale": "CELSIUS"},
    }
    updated_state = {**first_state, "value": {"value": 22, "scale": "CELSIUS"}}
    omitted_metric = {
        "namespace": "Alexa.RangeController",
        "name": "rangeValue",
        "instance": "9",
        "value": 35,
        "timeOfSample": "2026-11-27T12:34:00Z",
    }
    initial = [first_state, omitted_metric]
    poll = AsyncMock(
        side_effect=[{"aqm-entity": initial}, {"aqm-entity": [updated_state]}]
    )
    with (
        patch.object(AlexaAPI, "get_devices_gql", discovery),
        patch.object(AlexaAPI, "get_entity_state_gql", poll, create=True),
        patch.object(AlexaAPI, "get_entity_state", AsyncMock()) as phoenix,
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        # Platform setup is mocked, so discovery must publish before registration.
        assert not account["entities"]["sensor"]
        assert coordinator.data == {"aqm-entity": initial}
        if auth_interruption:
            account["login_obj"].status["login_successful"] = False
            await coordinator.async_refresh()
            assert coordinator.data is None
            assert poll.await_count == 1
            account["login_obj"].status["login_successful"] = True
        account["entities"]["sensor"]["AQMSERIAL0000001"] = {
            "Temperature": MagicMock(enabled=True, alexa_entity_id="aqm-entity")
        }
        account["should_get_network"] = True
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data == {"aqm-entity": [updated_state, omitted_metric]}
        assert account["should_get_network"] is True
        assert discovery.await_count == 2
        network_details.assert_not_awaited()
        phoenix.assert_not_awaited()
        assert poll.await_count == 2
        for call in poll.await_args_list:
            assert call.args == (account["login_obj"], ["aqm-entity"])
            assert call.kwargs == {
                "endpoints": [
                    {
                        "id": "aqm-endpoint",
                        "legacyAppliance": {"entityId": "aqm-entity"},
                    }
                ]
            }


@pytest.mark.parametrize("first_to_finish", [0, 1])
@pytest.mark.parametrize("conflicting_sample", [False, True])
async def test_overlapping_graphql_polls_keep_newest_samples(
    hass, amazon_api, aqm_endpoint, first_to_finish, conflicting_sample
):
    """Overlapping partial replies publish the newest sample for each metric."""
    devices, _ = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]

    def sample(instance, value, time):
        return {
            "namespace": "Alexa.RangeController",
            "name": "rangeValue",
            "instance": instance,
            "value": value,
            "timeOfSample": time,
        }

    entity_id = "aqm-entity"
    old_pm = sample("9", 10, "2026-11-27T12:00:00Z")
    old_voc = sample("3", 20, "2026-11-27T12:00:00Z")
    new_pm = sample("9", 30, "2026-11-27T12:02:00Z")
    new_voc = sample("3", 40, "2026-11-27T12:03:00Z")
    replies = [[new_pm], [new_voc]]
    if conflicting_sample:
        # This arrives from a fresh request, but Amazon sampled it earlier.
        replies[1].append(sample(9, 15, "2026-11-27T13:01:00+01:00"))

    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    next_poll = 0

    async def poll(*args, **kwargs):
        nonlocal next_poll
        if next_poll == 0:
            next_poll += 1
            return {entity_id: [old_pm, old_voc]}
        index = next_poll - 1
        next_poll += 1
        started[index].set()
        await release[index].wait()
        return {entity_id: replies[index]}

    with (
        patch.object(
            AlexaAPI, "get_devices_gql", AsyncMock(return_value=[aqm_endpoint])
        ),
        patch.object(AlexaAPI, "get_entity_state_gql", poll, create=True),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        account["entities"]["sensor"]["AQMSERIAL0000001"] = {
            "Temperature": MagicMock(enabled=True, alexa_entity_id=entity_id)
        }

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            # Older Home Assistant releases allow refreshes to overlap.
            refreshes = [tasks.create_task(coordinator._async_refresh())]
            await started[0].wait()
            refreshes.append(tasks.create_task(coordinator._async_refresh()))
            await started[1].wait()
            release[first_to_finish].set()
            await refreshes[first_to_finish]
            release[1 - first_to_finish].set()

        assert {
            str(state["instance"]): state for state in coordinator.data[entity_id]
        } == {
            "9": new_pm,
            "3": new_voc,
        }


@pytest.mark.parametrize("first_to_finish", [0, 1])
async def test_overlapping_polls_without_timestamps_keep_newest_samples(
    hass, amazon_api, aqm_endpoint, first_to_finish
):
    """A late older refresh must not republish its reading without a timestamp.

    Neither reply carries timeOfSample, so arrival order alone decides unless
    each refresh keeps the sequence number it was issued with.
    """
    devices, _ = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]

    def sample(value):
        return {
            "namespace": "Alexa.RangeController",
            "name": "rangeValue",
            "instance": "9",
            "value": value,
        }

    entity_id = "aqm-entity"
    initial = {entity_id: [sample(10)]}
    older = {entity_id: [sample(20)]}
    newer = {entity_id: [sample(30)]}
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    next_poll = 0

    async def poll(*args, **kwargs):
        nonlocal next_poll
        if next_poll == 0:
            next_poll += 1
            return initial
        index = next_poll - 1
        next_poll += 1
        started[index].set()
        await release[index].wait()
        return (older, newer)[index]

    with (
        patch.object(
            AlexaAPI, "get_devices_gql", AsyncMock(return_value=[aqm_endpoint])
        ),
        patch.object(AlexaAPI, "get_entity_state_gql", poll, create=True),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        account["entities"]["sensor"]["AQMSERIAL0000001"] = {
            "Temperature": MagicMock(enabled=True, alexa_entity_id=entity_id)
        }

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            refreshes = [tasks.create_task(coordinator._async_refresh())]
            await started[0].wait()
            refreshes.append(tasks.create_task(coordinator._async_refresh()))
            await started[1].wait()
            release[first_to_finish].set()
            await refreshes[first_to_finish]
            release[1 - first_to_finish].set()

        assert coordinator.data[entity_id] == newer[entity_id]


@pytest.mark.parametrize("first_to_finish", [0, 1])
@pytest.mark.parametrize("membership_change", ["register", "remove", "disable"])
async def test_overlapping_polls_publish_current_membership(
    hass, amazon_api, aqm_endpoint, first_to_finish, membership_change
):
    """Publish active entities and discard samples for obsolete membership."""
    devices, _ = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    other_endpoint = deepcopy(aqm_endpoint)
    other_endpoint["id"] = "other-endpoint"
    other_endpoint["legacyAppliance"].update(
        entityId="other-entity", applianceId="other-appliance"
    )

    def sample(value, time):
        return {
            "namespace": "Alexa.RangeController",
            "name": "rangeValue",
            "instance": "9",
            "value": value,
            "timeOfSample": time,
        }

    first_id, other_id = "aqm-entity", "other-entity"
    initial = {first_id: [sample(10, "2026-11-27T12:00:00Z")]}
    if membership_change != "register":
        initial[other_id] = [sample(20, "2026-11-27T12:00:00Z")]
    fresh = {
        first_id: [sample(30, "2026-11-27T12:01:00Z")],
        other_id: [sample(40, "2026-11-27T12:02:00Z")],
    }
    requested = []
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    async def poll(login, entity_ids, *, endpoints):
        requested.append(set(entity_ids))
        match len(requested):
            case 1:
                return initial
            case 2 | 3:
                index = len(requested) - 2
                started[index].set()
                await release[index].wait()
                entity_id = (first_id, other_id)[index]
                if membership_change != "register" and index == 0:
                    return fresh  # The old request includes the now-obsolete entity.
                return {entity_id: fresh[entity_id]} if entity_id in entity_ids else {}
            case _:
                return {}

    with (
        patch.object(
            AlexaAPI,
            "get_devices_gql",
            AsyncMock(return_value=[aqm_endpoint, other_endpoint]),
        ),
        patch.object(AlexaAPI, "get_entity_state_gql", poll, create=True),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        sensors = account["entities"]["sensor"]
        sensors["aqm"] = {
            "Temperature": MagicMock(enabled=True, alexa_entity_id=first_id)
        }
        other = MagicMock(enabled=True, alexa_entity_id=other_id)
        if membership_change != "register":
            sensors["other"] = {"Temperature": other}

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            refreshes = [tasks.create_task(coordinator._async_refresh())]
            await started[0].wait()
            if membership_change == "register":
                sensors["other"] = {"Temperature": other}
            elif membership_change == "remove":
                del sensors["other"]
            else:
                other.enabled = False
            refreshes.append(tasks.create_task(coordinator._async_refresh()))
            await started[1].wait()
            release[first_to_finish].set()
            await refreshes[first_to_finish]
            after_first = coordinator.data
            release[1 - first_to_finish].set()

        if membership_change == "register":
            assert requested[1:3] == [{first_id}, {first_id, other_id}]
            assert coordinator.data == fresh
        else:
            assert requested[1:3] == [{first_id, other_id}, {first_id}]
            assert other_id not in after_first
            assert coordinator.data == {first_id: fresh[first_id]}
            # Re-enabling with an empty response must not revive the old sample.
            other.enabled = True
            sensors["other"] = {"Temperature": other}
            await coordinator.async_refresh()
            assert requested[-1] == {first_id, other_id}
            assert coordinator.data == {first_id: fresh[first_id]}


@pytest.mark.parametrize("include_lists", [None, True, False])
async def test_setup_forwards_the_lists_once(hass, amazon_api, include_lists):
    """Only enabled accounts forward the list platform."""
    devices, network_details = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = []
    if include_lists is not None:
        hass.config_entries.async_update_entry(
            entry, options={CONF_INCLUDE_ALEXA_LISTS: include_lists}
        )

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ) as forward:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    enabled = include_lists is not False
    assert [call.args[1] for call in forward.await_args_list].count(["todo"]) == int(
        enabled
    )
    assert entry.runtime_data.get("todo_forwarded", False) is enabled
    assert entry.runtime_data["options"][CONF_INCLUDE_ALEXA_LISTS] is enabled
    assert "alexa_lists" not in entry.runtime_data or enabled


async def test_failed_notifications_fetch_keeps_snapshot(hass, amazon_api):
    """A notifications fetch that returns nothing must not look like no alarms."""
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    alarm = {
        "deviceSerialNumber": DEVICE_SERIAL,
        "type": "Alarm",
        "notificationIndex": "idx-1",
        "originalDate": "2026-11-02",
        "originalTime": "07:00:00.000",
        "status": "ON",
    }

    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch.object(
            AlexaAPI,
            "get_notifications",
            AsyncMock(side_effect=[[alarm], None, [{**alarm, "status": "OFF"}]]),
        ) as notifications,
        patch("custom_components.alexa_media.asyncio.sleep", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data

        def status():
            return account["notifications"][DEVICE_SERIAL]["Alarm"]["idx-1"]["status"]

        assert status() == "ON"
        for expected in ("ON", "OFF"):
            account["last_notif_poll"] = 0.0
            await account["coordinator"].async_refresh()
            await hass.async_block_till_done()
            assert status() == expected

    assert notifications.await_count == 3


async def test_alarm_settings_follow_the_echo(hass, amazon_api):
    """An Echo gets an ascending alarm switch and an alarm sound select."""
    entry, _device = _entry_with_registered_device(hass)
    devices, _ = amazon_api
    # A new dict on every call, as from Amazon
    devices.side_effect = lambda *_: [
        {
            "serialNumber": DEVICE_SERIAL,
            "accountName": "Kitchen Echo",
            "deviceType": "A3S5BH2HU6VAYF",
            "deviceFamily": "ECHO",
            "online": True,
            "appDeviceList": [],
            "clusterMembers": [],
            "parentClusters": [],
            "deviceOwnerCustomerId": "CUSTOMER",
            "softwareVersion": "123456",
            "capabilities": [
                "MUSIC_SKILL",
                "ASCENDING_ALARM_VOLUME",
                "CUSTOM_ALARM_TONE",
            ],
        }
    ]
    auth = {
        "authenticated": True,
        "canAccessPrimeMusicContent": False,
        "customerEmail": EMAIL,
        "customerId": "CUSTOMER",
        "customerName": "Test",
    }
    sound = {"id": "system_alerts_melodic_01", "displayName": "Simple Alarm"}
    registry = er.async_get(hass)

    def state(domain, suffix):
        entity_id = registry.async_get_entity_id(
            domain, DOMAIN, f"{DEVICE_SERIAL}_{suffix}"
        )
        return hass.states.get(entity_id).state

    with (
        patch.object(
            AlexaAPI,
            "get_ascending_alarm_states",
            AsyncMock(
                side_effect=[
                    [
                        {
                            "deviceSerialNumber": DEVICE_SERIAL,
                            "ascendingAlarmEnabled": True,
                        }
                    ],
                    [
                        {
                            "deviceSerialNumber": DEVICE_SERIAL,
                            "ascendingAlarmEnabled": False,
                        }
                    ],
                    None,
                    [],
                ]
            ),
        ),
        patch.object(
            AlexaAPI, "get_notification_sounds", AsyncMock(return_value=[sound])
        ),
        patch.object(
            AlexaAPI, "get_default_notification_sound", AsyncMock(return_value=sound)
        ),
        patch.object(AlexaAPI, "get_authentication", AsyncMock(return_value=auth)),
        # The media player's own API client isn't needed here
        patch(
            "custom_components.alexa_media.entity.AlexaAPI",
            MagicMock(return_value=AsyncMock()),
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        assert state("switch", "ascending_alarm") == "on"
        assert state("select", "alarm_sound") == "Simple Alarm"

        async def refresh():
            # Expire the cached devices
            hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache.clear()
            await account["coordinator"].async_refresh()
            await hass.async_block_till_done()

        await refresh()
        assert (
            account["devices"]["media_player"][DEVICE_SERIAL]["ascending_alarm"]
            is False
        )

        # A failed read keeps the last state
        await refresh()
        assert (
            account["devices"]["media_player"][DEVICE_SERIAL]["ascending_alarm"]
            is False
        )

        # A refresh without the Echo's state drops it rather than keeping the old one
        await refresh()
        assert (
            "ascending_alarm" not in account["devices"]["media_player"][DEVICE_SERIAL]
        )
        assert devices.await_count == 4
