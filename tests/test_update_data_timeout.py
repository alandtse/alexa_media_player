"""Tests that a get_devices timeout never prunes the device registry."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alexa_media.const import (
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_DEVICES,
    CONF_SCAN_INTERVAL,
    DATA_ALEXAMEDIA,
    DOMAIN,
)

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
        self.close = AsyncMock()
        self.save_cookiefile = AsyncMock()
        self.reset = AsyncMock()

    async def load_cookie(self):
        """Report that no cookie is stored."""
        return None

    async def login(self, cookies=None, **kwargs):
        """Log in successfully."""
        self.status["login_successful"] = True


@pytest.fixture
def amazon_api():
    """Patch the Amazon login layer and every Alexa API call the first refresh makes."""
    with (
        patch("custom_components.alexa_media.AlexaLogin", FakeAlexaLogin),
        patch(
            "custom_components.alexa_media.HTTP2EchoClient",
            MagicMock(return_value=MagicMock(async_run=AsyncMock())),
        ),
        patch.object(AlexaAPI, "get_devices", AsyncMock(return_value=[])) as devices,
        patch.object(AlexaAPI, "get_bluetooth", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_device_preferences", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_dnd_state", AsyncMock(return_value={})),
        patch.object(AlexaAPI, "get_notification_states", AsyncMock(return_value=[])),
        patch.object(AlexaAPI, "get_authentication", AsyncMock(return_value={})),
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
    assert hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]["should_get_network"] is True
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

        account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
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
    assert hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]["should_get_network"] is False
    registry = dr.async_get(hass)
    assert registry.async_get(echo_device.id) is not None
    assert registry.async_get(stale_device.id) is None


async def test_setup_forwards_the_lists_once(hass, amazon_api):
    """The account's to-do platform is forwarded with the account sensor."""
    devices, network_details = amazon_api
    entry, _ = _entry_with_registered_device(hass)
    devices.return_value = [_sample_echo_device()]
    network_details.return_value = []

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(return_value=None),
    ) as forward:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert [call.args[1] for call in forward.await_args_list].count(["todo"]) == 1
    assert hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]["todo_forwarded"] is True


@pytest.mark.parametrize("push_during_final_request", [False, True])
async def test_exhausted_push_does_not_hold_later_refresh(
    hass, amazon_api, monkeypatch, push_during_final_request
):
    """A poll bypasses exhausted pushes and a concurrent same-key push survives."""
    from custom_components import alexa_media

    entry, _ = _entry_with_registered_device(hass)
    monkeypatch.setattr(alexa_media, "LAST_CALLED_DEBOUNCE_S", 0)
    monkeypatch.setattr(alexa_media, "LAST_CALLED_RETRY_DELAY_S", 0)
    command = "PUSH_VOLUME_CHANGE"
    final_request = asyncio.Event()
    release = asyncio.Event()
    polled = asyncio.Event()
    attempts = 0

    def enqueue(ts):
        alexa_media._queue_last_called_activity(
            account,
            device_serial=DEVICE_SERIAL,
            customer_id="customer",
            activity_ts=ts,
            command=command,
        )
        trigger(command, ts)

    async def history(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == alexa_media.LAST_CALLED_RETRY_LIMIT + 1:
            final_request.set()
            await release.wait()
        return []

    async def direct_refresh(*args, **kwargs):
        polled.set()
        return None

    with (
        patch.object(AlexaAPI, "get_last_device_serial", side_effect=direct_refresh),
        patch.object(AlexaAPI, "get_customer_history_records", side_effect=history),
        patch.object(AlexaAPI, "get_lists", AsyncMock(return_value=[])),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
        await account["last_called_init_task"]
        await asyncio.wait_for(polled.wait(), timeout=2)
        polled.clear()
        trigger = account["last_called_probe_trigger"]
        enqueue(1_796_162_101_524)
        try:
            await asyncio.wait_for(final_request.wait(), timeout=2)
            if push_during_final_request:
                enqueue(1_796_162_101_525)
            release.set()
            if push_during_final_request:
                # The pending push should get its own complete probe burst.
                expected = 2 * (alexa_media.LAST_CALLED_RETRY_LIMIT + 1)
                async with asyncio.timeout(2):
                    while attempts < expected:
                        await asyncio.sleep(0.01)
            else:
                expected = alexa_media.LAST_CALLED_RETRY_LIMIT + 1
                await asyncio.sleep(0)

            trigger("POLL_REFRESH", None)
            await asyncio.wait_for(polled.wait(), timeout=2)
            assert attempts == expected
        finally:
            release.set()
            task = account["last_called_probe_task"]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
