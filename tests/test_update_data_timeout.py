"""Tests that a get_devices timeout never prunes the device registry."""

import asyncio
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime
from json import dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, hide_email
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from runtime_test_helpers import install_account

from custom_components.alexa_media import _get_inventory
from custom_components.alexa_media.connectivity import connectivity_state
from custom_components.alexa_media.const import (
    CONF_EXCLUDE_DEVICES,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONF_INCLUDE_ALEXA_LISTS,
    CONF_INCLUDE_DEVICES,
    CONF_SCAN_INTERVAL,
    DATA_ALEXAMEDIA,
    DOMAIN,
)
from custom_components.alexa_media.device_metadata import (
    DeviceMetadata,
    project_device_metadata,
)
from custom_components.alexa_media.discovery_routing import (
    discovery_routing,
    invalidate_discovery_authentication,
)
from custom_components.alexa_media.metrics import DataCache
from custom_components.alexa_media.smart_home_control import async_control_gql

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


@pytest.mark.parametrize(
    "outcome",
    [
        "newer_success",
        "newer_failure",
        "login_replaced",
        "same_login_reset",
        "same_login_reset_cleanup",
        "unloaded",
    ],
)
async def test_overlapping_discovery_publishes_only_current_success(
    hass, amazon_api, aqm_endpoint, outcome
):
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)

    def bulb(endpoint, name):
        return {
            "id": endpoint,
            "legacyAppliance": {
                **aqm_endpoint["legacyAppliance"],
                "entityId": "bulb",
                "applianceId": "bulb-appliance",
                "friendlyName": name,
                "applianceTypes": ["LIGHT"],
                "capabilities": [
                    {
                        "interfaceName": namespace,
                        "properties": {
                            "supported": [{"name": prop}],
                            "retrievable": True,
                            "proactivelyReported": True,
                        },
                    }
                    for namespace, prop in (
                        ("Alexa.PowerController", "powerState"),
                        (
                            "Alexa.ColorTemperatureController",
                            "colorTemperatureInKelvin",
                        ),
                    )
                ],
            },
        }

    older_started, release_older = asyncio.Event(), asyncio.Event()
    initial = [aqm_endpoint]
    older = [bulb("old-endpoint", "Older Bulb")]
    newer = [bulb("new-endpoint", "Newer Bulb")]
    requests = 0

    async def discover(login):
        nonlocal requests
        requests += 1
        if requests == 1:
            return initial
        if requests == 2:
            older_started.set()
            await release_older.wait()
            return older
        return None if outcome == "newer_failure" else newer

    state = AsyncMock(return_value={})
    setter = AsyncMock(return_value=True)
    with (
        patch.object(AlexaAPI, "get_devices_gql", discover),
        patch.object(AlexaAPI, "get_entity_state_gql", state),
        patch.object(AlexaAPI, "set_light_state_gql", setter),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        other_account = install_account(
            hass, "other@example.com", {"control_endpoint_snapshot": object()}
        )
        other_snapshot = other_account["control_endpoint_snapshot"]
        coordinator = account["coordinator"]
        old_login = account["login_obj"]
        routing = discovery_routing(account)
        cache = hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache
        cache_key = f"{EMAIL}_{entry.entry_id}_devices"
        original_owner = routing.owner
        assert routing.read_inventory(cache, cache_key) == [_sample_echo_device()]
        account["options"][CONF_EXTENDED_ENTITY_DISCOVERY] = True
        account["should_get_network"] = True
        reset_mocks = ExitStack()
        release_reset = asyncio.Event()
        check_login = None
        exercise_cleanup = outcome == "same_login_reset_cleanup"

        class EarlyAssertion(AssertionError):
            pass

        try:
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                stale = tasks.create_task(coordinator._async_refresh())
                await older_started.wait()
                if outcome in {
                    "login_replaced",
                    "same_login_reset",
                    "same_login_reset_cleanup",
                }:
                    if outcome == "login_replaced":
                        login = FakeAlexaLogin("amazon.com", EMAIL)
                        await login.login()
                        account["login_obj"] = login
                    else:
                        reset_started = asyncio.Event()

                        async def reset():
                            old_login.status.clear()
                            reset_started.set()
                            await release_reset.wait()

                        reset_mocks.enter_context(
                            patch.object(old_login.reset, "side_effect", reset)
                        )
                        check_login = reset_mocks.enter_context(
                            patch(
                                "custom_components.alexa_media.test_login_status",
                                AsyncMock(return_value=False),
                            )
                        )
                        hass.bus.async_fire(
                            "alexa_media_relogin_required", {"email": hide_email(EMAIL)}
                        )
                        await reset_started.wait()
                        if exercise_cleanup:
                            raise EarlyAssertion(
                                "test interrupted before reset release"
                            )
                    release_older.set()
                    await stale
                    assert requests == 2
                    assert "control_endpoint_snapshot" not in account
                    assert not account["devices"]["light"]
                    assert account["should_get_network"]
                    assert routing.owner is not original_owner
                    assert routing.endpoints is None
                    assert routing.read_inventory(cache, cache_key) is None
                    entity = SimpleNamespace(
                        _login=account["login_obj"],
                        hass=hass,
                        alexa_entity_id="aqm-entity",
                        coordinator=coordinator,
                    )
                    with pytest.raises(
                        HomeAssistantError, match="discovery is unavailable"
                    ):
                        await async_control_gql(entity, True)
                    setter.assert_not_awaited()
                    if outcome == "same_login_reset":
                        release_reset.set()
                        await hass.async_block_till_done()
                        check_login.assert_awaited_once_with(hass, entry, old_login)
                        await coordinator._async_refresh()
                        assert requests == 2
                        assert "control_endpoint_snapshot" not in account
                        await old_login.login()
                    await coordinator._async_refresh()
                else:
                    if outcome == "unloaded":
                        entry.runtime_data = None
                    else:
                        await coordinator._async_refresh()
                    release_older.set()
                    await stale
            assert other_account["control_endpoint_snapshot"] is other_snapshot
            if outcome == "unloaded":
                assert entry.runtime_data is None
                assert (
                    account["control_endpoint_snapshot"][1][0]["id"] == "aqm-endpoint"
                )
                return
            endpoint, name = (
                ("old-endpoint", "Older Bulb")
                if outcome == "newer_failure"
                else ("new-endpoint", "Newer Bulb")
            )
            login, endpoints = account["control_endpoint_snapshot"]
            assert login is account["login_obj"]
            assert endpoints == [
                {"id": endpoint, "legacyAppliance": {"entityId": "bulb"}}
            ]
            assert account["devices"]["light"][0]["name"] == name
            assert account["should_get_network"] is False
            assert any(
                call.kwargs["endpoints"] == endpoints for call in state.await_args_list
            )
            entity = SimpleNamespace(
                _login=login,
                hass=hass,
                alexa_entity_id="bulb",
                coordinator=SimpleNamespace(async_request_refresh=AsyncMock()),
            )
            assert await async_control_gql(entity, True)
            setter.assert_awaited_once_with(login, "bulb", True, endpoints=endpoints)
        except* EarlyAssertion:
            assert exercise_cleanup
        finally:
            release_reset.set()
            try:
                if check_login is not None:
                    await hass.async_block_till_done()
                    check_login.assert_awaited_once_with(hass, entry, old_login)
            finally:
                reset_mocks.close()
                entry.runtime_data = account


async def test_inventory_cache_newer_refresh_wins_after_reversed_completion(
    hass, amazon_api
):
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        login = account["login_obj"]
        cache = hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache
        key = f"{EMAIL}_{entry.entry_id}_devices"
        routing = discovery_routing(account)
        saved = routing.read_inventory(cache, key)
        assert saved == [_sample_echo_device()]
        await coordinator._async_refresh()
        devices.assert_awaited_once()
        assert routing.read_inventory(cache, key) == saved

        previous_waiting, release_previous = asyncio.Event(), asyncio.Event()
        cookie_calls = 0

        async def save_cookiefile():
            nonlocal cookie_calls
            cookie_calls += 1
            if cookie_calls == 1:
                previous_waiting.set()
                await release_previous.wait()

        login.save_cookiefile.side_effect = save_cookiefile
        older = [{**_sample_echo_device(), "accountName": "Older Echo"}]
        newer = [{**_sample_echo_device(), "accountName": "Newer Echo"}]
        devices.side_effect = [older, newer]
        cache.invalidate(key)
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            earlier = tasks.create_task(coordinator._async_refresh())
            await previous_waiting.wait()
            await coordinator._async_refresh()
            release_previous.set()
            await earlier
        assert cookie_calls == 2
        assert routing.read_inventory(cache, key) == newer
        assert "bluetooth_state" not in older[0]
        assert "bluetooth_state" not in newer[0]
        await coordinator._async_refresh()
        assert devices.await_count == 3


@pytest.mark.parametrize("replace_login", [False, True])
def test_inventory_cache_rejects_obsolete_owners_and_polls(replace_login):
    account = {"login_obj": object()}
    routing = discovery_routing(account)
    cache = DataCache()
    owner = routing.owner
    original_devices = [{"serialNumber": "newer", "features": []}]
    routing.publish_inventory(cache, "devices", owner, 2, original_devices)
    routing.publish_inventory(cache, "devices", owner, 1, [{"serialNumber": "older"}])
    cached = routing.read_inventory(cache, "devices")
    assert cached == original_devices
    cached[0]["features"].append("enriched")
    assert routing.read_inventory(cache, "devices") == original_devices
    if replace_login:
        account["login_obj"] = object()
        discovery_routing(account)
    else:
        invalidate_discovery_authentication(account)
    assert routing.read_inventory(cache, "devices") is None
    replacement_devices = [{"serialNumber": "replacement"}]
    routing.publish_inventory(cache, "devices", routing.owner, 3, replacement_devices)
    routing.publish_inventory(cache, "devices", owner, 4, original_devices)
    assert routing.read_inventory(cache, "devices") == replacement_devices


@pytest.mark.parametrize("first_to_finish", [0, 1])
@pytest.mark.parametrize("conflicting_sample", ["none", "older", "equal", "missing"])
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
    if conflicting_sample == "missing":
        del new_pm["timeOfSample"]
    replies = [[new_pm], [new_voc]]
    if conflicting_sample == "older":
        # This arrives from a fresh request, but Amazon sampled it earlier.
        replies[1].append(sample(9, 15, "2026-11-27T13:01:00+01:00"))
    elif conflicting_sample in {"equal", "missing"}:
        # Put the stale sample in the first request, regardless of finish order.
        replies[0] = [{**new_pm, "value": 15}]
        replies[1].append(new_pm)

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
        observation_key = (entity_id, ("Alexa.RangeController", "rangeValue", "9"))
        initial_sequence = coordinator.entity_sample_observations[observation_key][1]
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
        assert (
            coordinator.entity_sample_observations[observation_key][1]
            == initial_sequence + 2
        )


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


async def test_inventory_fallback_observes_shared_cache_inside_per_account_lock(
    monkeypatch,
):
    login = SimpleNamespace(email=EMAIL)
    other = SimpleNamespace(email="other@example.com")
    previous = [{"serialNumber": "echo", "online": False}]
    fresh = [{"serialNumber": "echo", "online": True}]
    monkeypatch.setattr(AlexaAPI, "devices", {EMAIL: previous})
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def get_response(_method, current_login, _uri, **kwargs):
        calls.append(current_login.email)
        if current_login is other:
            return [{"serialNumber": "other"}]
        if calls.count(EMAIL) == 1:
            started.set()
            await release.wait()
            return fresh
        return None

    async def decode(response, *_args):
        return (response,)

    monkeypatch.setattr(AlexaAPI, "_static_request", get_response)
    monkeypatch.setattr("alexapy.alexaapi.get_json_value", decode)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(_get_inventory(login))
        await started.wait()
        second = asyncio.Task(
            _get_inventory(login), loop=asyncio.get_running_loop(), eager_start=True
        )
        try:
            assert calls == [EMAIL]
            assert await _get_inventory(other) == ([{"serialNumber": "other"}], False)
        finally:
            release.set()
            fallback, cached = await second
    result, fresh_is_cached = first.result()
    assert not fresh_is_cached
    assert cached
    assert result == fallback == fresh
    assert result is not fallback
    assert result[0] is not fresh[0]


async def test_alexapy_fallback_does_not_publish_inventory_or_connectivity(
    hass, amazon_api, monkeypatch
):
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        routing = discovery_routing(account)
        connectivity = connectivity_state(account)
        cache = hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache
        key = f"{EMAIL}_{entry.entry_id}_devices"
        cache.invalidate(key)
        published = routing.inventory_sequence
        fallback = [_sample_echo_device()]
        monkeypatch.setattr(AlexaAPI, "devices", {EMAIL: fallback})
        devices.return_value = fallback
        connectivity.push(DEVICE_SERIAL, {"dopplerConnectionState": "OFFLINE"})
        await account["coordinator"]._async_refresh()
        assert routing.inventory_sequence == published
        assert routing.read_inventory(cache, key) is None
        assert connectivity.values[DEVICE_SERIAL] is False
        assert "bluetooth_state" not in fallback[0]


def _bluetooth_inventory(name):
    return {
        "bluetoothStates": [
            {
                "deviceSerialNumber": DEVICE_SERIAL,
                "pairedDeviceList": (
                    []
                    if name is None
                    else [
                        {
                            "friendlyName": name,
                            "profiles": ["A2DP-SOURCE"],
                            "connected": False,
                        }
                    ]
                ),
            }
        ]
    }


async def test_cached_inventory_retains_client_metadata_until_success(hass, amazon_api):
    """A partial refresh preserves the client fields until Amazon reports new ones."""
    devices, _ = amazon_api
    devices.return_value = [
        {
            **_sample_echo_device(),
            "appDeviceList": [],
            "clusterMembers": [],
            "parentClusters": [],
            "deviceOwnerCustomerId": "CUSTOMER",
            "capabilities": ["MUSIC_SKILL", "PAIR_BT_SOURCE"],
        }
    ]
    configured = {
        "devicePreferences": [
            {
                "deviceSerialNumber": DEVICE_SERIAL,
                "locale": "en-CA",
                "timeZoneId": "America/Vancouver",
            }
        ]
    }
    enabled = {
        "doNotDisturbDeviceStatusList": [
            {"deviceSerialNumber": DEVICE_SERIAL, "enabled": True}
        ]
    }
    entry, _device = _entry_with_registered_device(hass)
    with (
        patch.object(
            AlexaAPI,
            "get_authentication",
            AsyncMock(
                return_value={
                    "authenticated": True,
                    "canAccessPrimeMusicContent": False,
                    "customerEmail": EMAIL,
                    "customerId": "CUSTOMER",
                    "customerName": "Test",
                }
            ),
        ),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(return_value=_bluetooth_inventory("Stereo")),
        ) as bt,
        patch.object(
            AlexaAPI, "get_device_preferences", AsyncMock(return_value=configured)
        ) as preferences,
        patch.object(AlexaAPI, "get_dnd_state", AsyncMock(return_value=enabled)) as dnd,
        patch(
            "custom_components.alexa_media.entity.AlexaAPI",
            MagicMock(return_value=AsyncMock()),
        ),
        patch(
            "custom_components.alexa_media.HTTP2EchoClient",
            MagicMock(return_value=MagicMock(async_run=AsyncMock())),
        ) as http2,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        client = account["entities"]["media_player"][DEVICE_SERIAL]
        assert client.source_list == ["Local Speaker", "Stereo"]
        assert client.extra_state_attributes["locale"] == "en-CA"
        assert client._timezone == "America/Vancouver"
        assert client.dnd_state is True

        never_finishes = asyncio.Event()

        async def bluetooth_timeout(_login):
            await never_finishes.wait()

        bt.side_effect = bluetooth_timeout
        preferences.return_value = None
        dnd.return_value = {}
        with patch("custom_components.alexa_media.PER_TASK_API_TIMEOUT", 0.01):
            await coordinator._async_refresh()
        devices.assert_awaited_once()
        assert client.source_list == ["Local Speaker", "Stereo"]
        assert client.extra_state_attributes["locale"] == "en-CA"
        assert client._timezone == "America/Vancouver"
        assert client.dnd_state is True

        # The cached inventory has expired; AlexaPy falls back to its own list.
        # Successful optional observations still apply to the owned inventory.
        cache = hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache
        cache.invalidate(f"{EMAIL}_{entry.entry_id}_devices")
        fallback = devices.return_value
        with patch.object(AlexaAPI, "devices", {EMAIL: fallback}):
            bt.side_effect = None
            bt.return_value = _bluetooth_inventory(None)
            await coordinator._async_refresh()
        assert client.source_list == ["Local Speaker"]
        assert client.extra_state_attributes["locale"] == "en-CA"
        assert discovery_routing(account).last_inventory is not fallback

        bt.side_effect = None
        bt.return_value = _bluetooth_inventory(None)
        preferences.return_value = {"devicePreferences": []}
        dnd.return_value = {"doNotDisturbDeviceStatusList": []}
        await coordinator._async_refresh()
        assert client.source_list == ["Local Speaker"]
        assert client.extra_state_attributes["locale"] == "en-US"
        assert client._timezone == "UTC"
        assert client.dnd_state is None

        bt.return_value = _bluetooth_inventory("Recovered")
        preferences.return_value = configured
        dnd.return_value = enabled
        await coordinator._async_refresh()
        assert client.source_list == ["Local Speaker", "Recovered"]
        assert client.extra_state_attributes["locale"] == "en-CA"
        assert client.dnd_state is True

        older_started, release_older = asyncio.Event(), asyncio.Event()
        attempts = 0

        async def overlapping_bluetooth(_login):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                older_started.set()
                await release_older.wait()
                return _bluetooth_inventory("Stale")
            return _bluetooth_inventory("Push source")

        callback = http2.call_args.kwargs["msg_callback"]
        message = {
            "directive": {
                "payload": {
                    "renderingUpdates": [
                        {
                            "resourceMetadata": dumps(
                                {
                                    "command": "PUSH_BLUETOOTH_STATE_CHANGE",
                                    "payload": dumps(
                                        {
                                            "dopplerId": {
                                                "deviceSerialNumber": DEVICE_SERIAL
                                            },
                                            "bluetoothEvent": "DEVICE_CONNECTED",
                                            "bluetoothEventSuccess": True,
                                        }
                                    ),
                                }
                            ),
                        }
                    ]
                }
            }
        }
        bt.side_effect = overlapping_bluetooth
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(coordinator._async_refresh())
            await older_started.wait()
            try:
                await callback(message)
                await hass.async_block_till_done()
                assert client.source_list == ["Local Speaker", "Push source"]
            finally:
                release_older.set()
        assert client.source_list == ["Local Speaker", "Push source"]

        bt.side_effect = None
        bt.return_value = None
        preferences.return_value = None
        dnd.return_value = None
        invalidate_discovery_authentication(account)
        await coordinator._async_refresh()
        assert client.source_list == ["Local Speaker"]
        assert client.extra_state_attributes["locale"] == "en-US"
        assert client.dnd_state is None


def test_optional_metadata_is_account_owned_and_pruned():
    first = {"login_obj": object()}
    other = {"login_obj": object()}
    first_metadata = discovery_routing(first).device_metadata
    other_metadata = discovery_routing(other).device_metadata
    row = _bluetooth_inventory("First")["bluetoothStates"]
    for metadata in (first_metadata, other_metadata):
        metadata.inventory(metadata.begin(), [_sample_echo_device()])
    earlier = first_metadata.begin()
    later = first_metadata.begin()
    assert first_metadata.publish("bluetooth", later, row)
    assert not first_metadata.publish("bluetooth", earlier, [])
    assert first_metadata.read("bluetooth", DEVICE_SERIAL) == row[0]
    assert other_metadata.read("bluetooth", DEVICE_SERIAL) is None
    first_metadata.inventory(first_metadata.begin(), [])
    assert first_metadata.read("bluetooth", DEVICE_SERIAL) is None
    first_metadata.inventory(first_metadata.begin(), [_sample_echo_device()])
    assert first_metadata.publish_bluetooth(DEVICE_SERIAL, earlier, row) is None
    assert first_metadata.read("bluetooth", DEVICE_SERIAL) is None


async def test_alexapy_fallback_cannot_seed_reauthenticated_inventory(
    hass, amazon_api, monkeypatch
):
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        foreign_serial = "OBSOLETE_ACCOUNT_DEVICE"
        fallback = [{**_sample_echo_device(), "serialNumber": foreign_serial}]
        monkeypatch.setattr(AlexaAPI, "devices", {EMAIL: fallback})
        devices.return_value = fallback
        invalidate_discovery_authentication(account)
        await account["coordinator"]._async_refresh()
        routing = discovery_routing(account)
        assert routing.inventory_sequence == 0
        assert foreign_serial not in account["devices"]["media_player"]
        assert foreign_serial not in connectivity_state(account).values


def test_malformed_optional_metadata_preserves_snapshot_and_skips_bad_serials():
    metadata = DeviceMetadata()
    metadata.inventory(metadata.begin(), [{"serialNumber": "A"}])
    good = {"deviceSerialNumber": "A", "locale": "en-CA"}
    assert metadata.publish("preferences", metadata.begin(), [good])
    prior = metadata.snapshots["preferences"][0]
    assert not metadata.publish("preferences", metadata.begin(), [{}])
    assert metadata.snapshots["preferences"][0] == prior
    assert metadata.read("preferences", "A") == good
    assert metadata.publish(
        "preferences", metadata.begin(), [{"deviceSerialNumber": []}, good]
    )
    assert metadata.read("preferences", "A") == good
    assert metadata.publish("preferences", metadata.begin(), [])
    assert metadata.read("preferences", "A") is None


def test_optional_metadata_push_omission_and_reintroduced_serial():
    metadata = DeviceMetadata()
    metadata.inventory(metadata.begin(), [{"serialNumber": "A"}, {"serialNumber": "B"}])
    row = {"deviceSerialNumber": "A", "pairedDeviceList": [{"friendlyName": "Stereo"}]}
    assert metadata.publish("bluetooth", metadata.begin(), [row])
    assert (
        metadata.publish_bluetooth("A", metadata.begin(), [{"deviceSerialNumber": "B"}])
        is None
    )
    assert metadata.read("bluetooth", "A") == row
    assert metadata.publish_bluetooth(
        "A", metadata.begin(), [{**row, "pairedDeviceList": []}]
    )
    assert metadata.read("bluetooth", "A")["pairedDeviceList"] == []
    started = metadata.begin()
    metadata.inventory(metadata.begin(), [{"serialNumber": "B"}])
    metadata.inventory(metadata.begin(), [{"serialNumber": "A"}, {"serialNumber": "B"}])
    a = {"deviceSerialNumber": "A", "enabled": True}
    b = {"deviceSerialNumber": "B", "enabled": False}
    assert metadata.publish("dnd", started, [a, b])
    assert metadata.accepted_rows("dnd") == [b]


def test_project_optional_metadata_retains_and_clears():
    metadata = DeviceMetadata()
    device = {
        "serialNumber": "A",
        "capabilities": ["TIMERS_AND_ALARMS", "ASCENDING_ALARM_VOLUME"],
    }
    devices = {"switch": {}, "number": {}}
    metadata.inventory(metadata.begin(), [device])
    data = {
        "bluetooth": {"pairedDeviceList": []},
        "preferences": {"locale": "en-CA", "timeZoneId": "America/Vancouver"},
        "dnd": {"enabled": False},
        "ascending_alarm": {"ascendingAlarmEnabled": True},
        "notification": {"volumeLevel": 30, "softwareVersion": "1"},
    }
    for kind, fields in data.items():
        metadata.publish(
            kind, metadata.begin(), [{"deviceSerialNumber": "A", **fields}]
        )
    project_device_metadata(device, metadata, devices)
    assert device["locale"] == "en-CA"
    assert device["dnd"] is False
    assert device["notification_volume"] == 30
    assert device["ascending_alarm"] is True
    assert device["bluetooth_state"]["pairedDeviceList"] == []
    for kind in data:
        assert not metadata.publish(kind, metadata.begin(), None)
    project_device_metadata(device, metadata, devices)
    assert device["locale"] == "en-CA"
    for kind in data:
        assert metadata.publish(kind, metadata.begin(), [])
    project_device_metadata(device, metadata, devices)
    assert device == {
        "serialNumber": "A",
        "capabilities": ["TIMERS_AND_ALARMS", "ASCENDING_ALARM_VOLUME"],
    }


@pytest.mark.asyncio
async def test_rediscovery_invalidates_only_changed_endpoint_samples(
    hass, amazon_api, aqm_endpoint
):
    """A legacy ID reused for a new endpoint cannot inherit the old readings."""
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    stable = {
        **aqm_endpoint,
        "id": "stable-endpoint",
        "legacyAppliance": {
            **aqm_endpoint["legacyAppliance"],
            "entityId": "stable",
        },
    }
    discovery = AsyncMock(
        side_effect=[
            [aqm_endpoint, stable],
            [{**aqm_endpoint, "id": "replacement"}, stable],
        ]
    )
    metric = {
        "namespace": "Alexa.RangeController",
        "name": "rangeValue",
        "instance": "9",
        "value": 35,
    }
    poll = AsyncMock(
        side_effect=[
            {"aqm-entity": [metric], "stable": [metric]},
            {},
            {},
        ]
    )
    with (
        patch.object(AlexaAPI, "get_devices_gql", discovery),
        patch.object(AlexaAPI, "get_entity_state_gql", poll),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        coordinator = account["coordinator"]
        assert coordinator.data == {"aqm-entity": [metric], "stable": [metric]}
        account["entities"]["sensor"]["test"] = {
            "Temperature": MagicMock(enabled=True, alexa_entity_id="aqm-entity"),
            "Battery": MagicMock(enabled=True, alexa_entity_id="stable"),
        }
        coordinator.light_brightness_observations["aqm-entity"] = {"old": object()}
        coordinator.light_color_observations["aqm-entity"] = {"old": object()}
        account["should_get_network"] = True
        await coordinator._async_refresh()
        assert coordinator.data == {"stable": [metric]}
        assert "aqm-entity" not in coordinator.light_brightness_observations
        assert "aqm-entity" not in coordinator.light_color_observations
        assert all(
            key[0] != "aqm-entity" for key in coordinator.entity_sample_observations
        )


async def test_initial_empty_inventory_distinguishes_success_from_fallback(monkeypatch):
    login = SimpleNamespace(email=EMAIL)
    monkeypatch.setattr(AlexaAPI, "devices", {})
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(side_effect=[None, [], None])
    )

    async def decode(response, *_args):
        return (response,)

    monkeypatch.setattr("alexapy.alexaapi.get_json_value", decode)
    assert await _get_inventory(login) == ([], True)
    assert EMAIL not in AlexaAPI.devices
    assert await _get_inventory(login) == ([], False)
    assert EMAIL in AlexaAPI.devices
    assert await _get_inventory(login) == ([], True)


async def test_confirmed_empty_inventory_prunes_owned_metadata(
    hass, amazon_api, monkeypatch
):
    devices, _ = amazon_api
    devices.return_value = [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        account = entry.runtime_data
        routing = discovery_routing(account)
        metadata = routing.device_metadata
        assert DEVICE_SERIAL in metadata.serials
        cache = hass.data[DATA_ALEXAMEDIA]["metrics"].api_cache
        cache.invalidate(f"{EMAIL}_{entry.entry_id}_devices")
        monkeypatch.setattr(AlexaAPI, "devices", {})

        # Model the pinned API's successful empty list, not its fallback marker.
        async def empty_inventory(login):
            fresh = []
            AlexaAPI.devices[login.email] = fresh
            return fresh

        devices.side_effect = empty_inventory
        await account["coordinator"]._async_refresh()
        assert routing.last_inventory == []
        assert metadata.serials == {}
