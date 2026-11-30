"""Tests that a get_devices timeout never prunes the device registry."""

import asyncio
from datetime import datetime
import time
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alexa_media import _queue_last_called_activity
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


@pytest.mark.parametrize("push", [True, False], ids=["push-history", "direct-probe"])
async def test_last_called_probe_waiting_on_forced_refresh_respects_429(
    hass, amazon_api, push
):
    """A probe already waiting for the account lock checks the new 429 deadline."""
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.alexa_media._async_update_last_called_background",
            new_callable=AsyncMock,
        ),
        patch.object(AlexaAPI, "get_last_device_serial", AsyncMock(return_value=None)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
        startup_probe = account["last_called_probe_task"]
        startup_probe.cancel()
        await asyncio.gather(startup_probe, return_exceptions=True)
        account["last_called_probe_event"].clear()

    lock = account["last_called_api_lock"]
    probe_event = account["last_called_probe_event"]
    probe_at_lock = asyncio.Event()
    force_started = asyncio.Event()
    release_force = asyncio.Event()
    expire_backoff = asyncio.Event()
    probe_waiting_or_requested = asyncio.Event()
    probe_requested = asyncio.Event()
    clock = MagicMock(wraps=time)
    clock.monotonic.return_value = 100.0
    acquire, wait = lock.acquire, probe_event.wait
    timestamp = 1700000000000 if push else None
    command = "PUSH_ACTIVITY" if push else "GLOBAL_REFRESH"

    async def track_acquire():
        if lock.locked():
            probe_at_lock.set()
        return await acquire()

    async def track_wait():
        if not probe_event.is_set() and account["last_called_probe_next_allowed"] > 100:
            probe_waiting_or_requested.set()
            await expire_backoff.wait()
            return await asyncio.wait_for(wait(), timeout=0.01)
        return await wait()

    async def auto_read(*args, **kwargs):
        probe_requested.set()
        probe_waiting_or_requested.set()
        return [] if push else None

    async def direct_read(login, *, items=None):
        if items is not None:
            return await auto_read()
        force_started.set()
        await release_force.wait()
        raise AlexapyTooManyRequestsError

    with (
        patch("custom_components.alexa_media.time", clock),
        patch("custom_components.alexa_media.LAST_CALLED_DEBOUNCE_S", 0.0),
        patch("custom_components.alexa_media.LAST_CALLED_RETRY_LIMIT", 0),
        patch(
            "custom_components.alexa_media.random.uniform",
            side_effect=lambda lo, hi: lo,
        ),
        patch.object(lock, "acquire", side_effect=track_acquire),
        patch.object(probe_event, "wait", side_effect=track_wait),
        patch.object(
            AlexaAPI, "get_last_device_serial", side_effect=direct_read
        ) as direct,
        patch.object(
            AlexaAPI, "get_customer_history_records", side_effect=auto_read
        ) as history,
    ):
        force = asyncio.create_task(
            hass.services.async_call(
                DOMAIN, "update_last_called", {"email": [EMAIL]}, blocking=True
            )
        )
        try:
            await asyncio.wait_for(force_started.wait(), timeout=2)
            if push:
                _queue_last_called_activity(
                    account,
                    device_serial=DEVICE_SERIAL,
                    customer_id=None,
                    activity_ts=timestamp,
                    command=command,
                )
            trigger = account["last_called_probe_trigger"]
            trigger(command, timestamp)
            await asyncio.wait_for(probe_at_lock.wait(), timeout=2)
            release_force.set()
            await force
            await asyncio.wait_for(probe_waiting_or_requested.wait(), timeout=2)
            assert not probe_requested.is_set()
            assert account["last_called_probe_next_allowed"] == 130.0
            direct.assert_awaited_once_with(account["login_obj"])
            history.assert_not_awaited()

            clock.monotonic.return_value = 130.0
            expire_backoff.set()
            await asyncio.wait_for(probe_requested.wait(), timeout=2)
            assert history.await_count == int(push)
            assert direct.await_count == (1 if push else 2)
        finally:
            release_force.set()
            await force
            assert await hass.config_entries.async_unload(entry.entry_id)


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
