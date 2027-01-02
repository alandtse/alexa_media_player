"""Coverage-focused tests for edge paths in the Alexa media player platform."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import hashlib
import os
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from alexapy import AlexapyLoginError
from homeassistant.components.media_player.const import (
    ATTR_GROUP_MEMBERS,
    ATTR_MEDIA_ANNOUNCE,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL, STATE_UNAVAILABLE
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
import pytest
from runtime_test_helpers import attach_account, install_account

from custom_components.alexa_media import media_player as mp
from custom_components.alexa_media.const import (
    CONF_PUBLIC_URL,
    CONF_QUEUE_DELAY,
    DATA_ALEXAMEDIA,
    DEFAULT_PUBLIC_URL,
    DEFAULT_QUEUE_DELAY,
    LOCAL_SPEAKER,
    PUBLIC_URL_ERROR_MESSAGE,
    STREAMING_ERROR_MESSAGE,
    UPLOAD_PATH,
)
from custom_components.alexa_media.exceptions import TimeoutException
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.media_player import (
    SUPPORT_ALEXA,
    AlexaClient,
    async_setup_entry,
    async_setup_platform,
    async_unload_entry,
    create_www_directory,
)
from custom_components.alexa_media.switch import RepeatSwitch

EMAIL = "test@example.com"
SERIAL = "SERIAL"


def _login(email: str = EMAIL, url: str = "amazon.com"):
    login = MagicMock()
    login.email = email
    login.url = url
    login.session.closed = False
    login.status = {"login_successful": True}
    login.stats = {}
    return login


def _client(
    serial: str = SERIAL,
    name: str = "Living room",
    email: str = EMAIL,
    second: int = 0,
    hass=None,
    available: bool = True,
    cls=AlexaClient,
):
    login = _login(email)
    client = cls(None, login) if cls is AlexaClient else cls.__new__(cls)
    if cls is not AlexaClient:
        AlexaClient.__init__(client, None, login)
    client.hass = hass
    client.entity_id = "media_player.living_room"
    client._device_serial_number = serial
    client._device_name = name
    client._available = available
    client._capabilities = ["MUSIC_SKILL"]
    client._device_family = "ECHO"
    client._device_type = "A3S5BH2HU6VAYF"
    client._device_type_friendly_name = None
    client._software_version = "1"
    client._app_device_list = []
    client._parent_clusters = []
    client._cluster_members = []
    client._locale = "en-US"
    client._timezone = "UTC"
    client._second_account_index = second
    client._attr_supported_features = SUPPORT_ALEXA
    client.alexa_api = MagicMock()
    client.alexa_api.update_login = MagicMock(return_value=False)
    for method in (
        "set_volume",
        "play",
        "pause",
        "stop",
        "next",
        "previous",
        "send_tts",
        "send_announcement",
        "send_mobilepush",
        "send_dropin_notification",
        "send_sequence",
        "run_routine",
        "play_sound",
        "run_skill",
        "set_background",
        "run_custom",
        "play_music",
        "shuffle",
        "repeat",
        "disconnect_bluetooth",
        "set_bluetooth",
    ):
        setattr(client.alexa_api, method, AsyncMock(return_value=None))
    client.schedule_update_ha_state = MagicMock()
    client.async_schedule_update_ha_state = MagicMock()
    client.async_update = AsyncMock(return_value=None)
    client._device_type = "A3S5BH2HU6VAYF"
    client.alexa_api._device = SimpleNamespace(
        device_serial_number=serial, _device_type=client._device_type
    )
    client.alexa_api._post_request = AsyncMock(return_value=object())
    return client


def _device(serial: str = SERIAL, name: str = "Living room", **overrides):
    device = {
        "accountName": name,
        "deviceFamily": "ECHO",
        "deviceType": "A3S5BH2HU6VAYF",
        "deviceTypeFriendlyName": "Echo (Gen3)",
        "serialNumber": serial,
        "appDeviceList": [],
        "deviceOwnerCustomerId": "CUSTOMER",
        "softwareVersion": "1",
        "online": True,
        "capabilities": ["MUSIC_SKILL"],
        "clusterMembers": [],
        "parentClusters": [],
        "auth_info": {
            "authenticated": True,
            "canAccessPrimeMusicContent": True,
            "customerEmail": EMAIL,
            "customerId": "CUSTOMER",
            "customerName": "Test",
        },
    }
    device.update(overrides)
    return device


def _hass_with_account(
    values: dict | None = None,
    email: str = EMAIL,
    *,
    consume_tasks: bool = True,
):
    hass = MagicMock()
    runtime_values = {
        "entities": {"media_player": {}},
        "devices": {"media_player": {}},
        "options": {
            CONF_QUEUE_DELAY: DEFAULT_QUEUE_DELAY,
            CONF_PUBLIC_URL: "https://ha.example",
        },
    }
    if values:
        runtime_values.update(values)
    runtime = install_account(hass, email, runtime_values)
    hass.data = {DATA_ALEXAMEDIA: {}}
    if consume_tasks:

        def _consume(coro):
            if hasattr(coro, "close"):
                coro.close()
            return MagicMock()

        hass.async_create_task = MagicMock(side_effect=_consume)
    else:
        hass.async_create_task = lambda coro: asyncio.create_task(coro)
    return hass, runtime


def _bind_account(hass, runtime, client):
    runtime["login_obj"] = client._login
    return runtime


def _track_tasks(hass):
    """Create background tasks for real and return them for draining."""
    tasks = []

    def _create(coro, *_args, **_kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    hass.async_create_task = MagicMock(side_effect=_create)
    return tasks


@pytest.mark.asyncio
async def test_create_www_directory_creates_missing_and_skips_existing(tmp_path):
    hass = MagicMock()
    hass.config.path.side_effect = lambda part: str(tmp_path / part)

    async def _run(func, *args):
        return func(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=_run)

    real_makedirs = os.makedirs
    with patch.object(mp.os, "makedirs", side_effect=real_makedirs) as makedirs:
        await create_www_directory(hass)
        assert (tmp_path / "www").is_dir()
        assert (tmp_path / UPLOAD_PATH).is_dir()
        assert [call.args[0] for call in makedirs.call_args_list] == [
            str(tmp_path / "www"),
            str(tmp_path / UPLOAD_PATH),
        ]

        makedirs.reset_mock()
        await create_www_directory(hass)
        makedirs.assert_not_called()
    assert hass.async_add_executor_job.await_count == 2


class _FakeClient:
    created = []

    def __init__(self, device, login, second_account_index):
        self.device = device
        self.login = login
        self.second = second_account_index
        self.inited = None
        self.removed = False
        _FakeClient.created.append(self)

    async def init(self, device):
        self.inited = device

    async def async_remove(self):
        self.removed = True


@pytest.mark.asyncio
async def test_async_setup_platform_creates_devices_and_clusters():
    _FakeClient.created = []
    hass, runtime = _hass_with_account()
    login = _login()
    runtime["login_obj"] = login
    runtime["devices"]["media_player"] = {
        "PARENT": _device("PARENT", "Group", parentClusters=[]),
        "CHILD": _device("CHILD", "Kitchen", parentClusters=["PARENT"]),
        "CHILD2": _device("CHILD2", "Office", parentClusters=["PARENT"]),
        "EXISTING": _device("EXISTING", "Hall"),
    }
    existing = MagicMock()
    runtime["entities"]["media_player"]["EXISTING"] = existing
    runtime["second_account_index"] = 1
    runtime["account_sensor_forwarded"] = True
    sensor_adder = MagicMock()
    runtime["sensor_add_devices"] = sensor_adder
    config = {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}

    with (
        patch.object(mp, "create_www_directory", AsyncMock()),
        patch.object(mp, "AlexaClient", _FakeClient),
        patch.object(mp, "add_devices", AsyncMock(return_value=True)) as add_devices,
        patch.object(mp, "DEPENDENT_ALEXA_COMPONENTS", ["media_player", "sensor"]),
        patch.object(
            mp, "async_load_platform", MagicMock(return_value="platform_task")
        ) as load_platform,
        patch(
            "custom_components.alexa_media.sensor.async_setup_platform",
            AsyncMock(),
        ) as setup_sensors,
    ):
        result = await async_setup_platform(hass, config, MagicMock())

    assert result is True
    assert len(_FakeClient.created) == 3
    assert all(c.inited for c in _FakeClient.created)
    assert runtime["entities"]["media_player"]["EXISTING"] is existing
    assert set(runtime["entities"]["media_player"]) == {
        "PARENT",
        "CHILD",
        "CHILD2",
        "EXISTING",
    }
    add_devices.assert_awaited_once()
    assert add_devices.await_args.args[1] == _FakeClient.created
    for client in _FakeClient.created:
        assert (
            runtime["entities"]["media_player"][client.device["serialNumber"]] is client
        )
    assert runtime["devices"]["media_player"]["PARENT"]["clusterMembers"] == [
        "CHILD",
        "CHILD2",
    ]
    setup_sensors.assert_awaited_once_with(hass, config, sensor_adder)
    load_platform.assert_called_once()
    assert load_platform.call_args.args[1] == "media_player"
    hass.async_create_task.assert_called_once()


@pytest.mark.asyncio
async def test_async_setup_platform_uses_discovery_and_unions_cluster_members():
    _FakeClient.created = []
    hass, runtime = _hass_with_account()
    login = _login()
    runtime["login_obj"] = login
    runtime["devices"]["media_player"] = {
        "PARENT": _device("PARENT", "Group", clusterMembers=None),
        "CHILD": _device("CHILD", "Kitchen", parentClusters=["PARENT"]),
        "CHILD2": _device("CHILD2", "Office", parentClusters=["PARENT"]),
    }
    discovery = {"config": {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}}
    with (
        patch.object(mp, "create_www_directory", AsyncMock()),
        patch.object(mp, "AlexaClient", _FakeClient),
        patch.object(mp, "add_devices", AsyncMock(return_value=True)),
    ):
        assert await async_setup_platform(
            hass, None, MagicMock(), discovery_info=discovery
        )

    assert runtime["devices"]["media_player"]["PARENT"]["clusterMembers"] == [
        "CHILD",
        "CHILD2",
    ]
    assert set(runtime["entities"]["media_player"]) == {"PARENT", "CHILD", "CHILD2"}


@pytest.mark.asyncio
async def test_async_setup_platform_preserves_existing_cluster_members():
    _FakeClient.created = []
    hass, runtime = _hass_with_account()
    runtime["login_obj"] = _login()
    runtime["devices"]["media_player"] = {
        "PARENT": _device("PARENT", "Group", clusterMembers=["CHILD", "KEEPME"]),
        "CHILD": _device("CHILD", "Kitchen", parentClusters=["PARENT"]),
        "CHILD2": _device("CHILD2", "Office", parentClusters=["PARENT"]),
    }
    with (
        patch.object(mp, "create_www_directory", AsyncMock()),
        patch.object(mp, "AlexaClient", _FakeClient),
        patch.object(mp, "add_devices", AsyncMock(return_value=True)),
    ):
        assert await async_setup_platform(
            hass, {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}, MagicMock()
        )

    assert runtime["devices"]["media_player"]["PARENT"]["clusterMembers"] == [
        "CHILD",
        "KEEPME",
        "CHILD2",
    ]


@pytest.mark.asyncio
async def test_async_setup_platform_requires_account_and_no_dependent_load():
    hass, runtime = _hass_with_account()
    with patch.object(mp, "create_www_directory", AsyncMock()):
        with pytest.raises(ConfigEntryNotReady):
            await async_setup_platform(hass, {}, MagicMock())

    # No new devices and add_devices returns False -> no dependent reload.
    hass2, runtime2 = _hass_with_account()
    login = _login()
    runtime2["login_obj"] = login
    runtime2["devices"]["media_player"] = {"EXISTING": _device("EXISTING", "Hall")}
    runtime2["entities"]["media_player"]["EXISTING"] = MagicMock()
    with (
        patch.object(mp, "create_www_directory", AsyncMock()),
        patch.object(mp, "add_devices", AsyncMock(return_value=False)),
        patch.object(mp, "DEPENDENT_ALEXA_COMPONENTS", ["notify"]),
        patch.object(mp, "async_load_platform", MagicMock()) as load_platform,
    ):
        result = await async_setup_platform(
            hass2, {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}, MagicMock()
        )
    assert result is False
    load_platform.assert_not_called()


@pytest.mark.asyncio
async def test_async_setup_platform_dependent_load_when_entry_already_setup():
    _FakeClient.created = []
    hass, runtime = _hass_with_account()
    login = _login()
    runtime["login_obj"] = login
    runtime["devices"]["media_player"] = {"NEW": _device("NEW", "Kitchen")}
    runtime["entities"]["media_player"] = {"OLD": MagicMock()}
    runtime["account_sensor_forwarded"] = True
    config = {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}

    # First platform add with existing entry setup triggers load_platform loop.
    with (
        patch.object(mp, "create_www_directory", AsyncMock()),
        patch.object(mp, "AlexaClient", _FakeClient),
        patch.object(mp, "add_devices", AsyncMock(return_value=True)),
        patch.object(mp, "DEPENDENT_ALEXA_COMPONENTS", ["notify", "sensor"]),
        patch.object(
            mp, "async_load_platform", MagicMock(return_value="task")
        ) as load_platform,
    ):
        await async_setup_platform(hass, config, MagicMock())

    # sensor is forwarded separately, only notify uses async_load_platform.
    assert load_platform.call_count == 1
    assert load_platform.call_args.args[1] == "notify"


@pytest.mark.asyncio
async def test_async_setup_entry_loads_and_forwards_components():
    entry = MagicMock()
    entry.data = {
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: "secret",  # noqa: S105
        CONF_URL: "amazon.com",
    }
    entry.options = {}
    runtime = attach_account(
        entry,
        {
            "entities": {
                "media_player": {},
                "notify": {},
                "switch": [],
            },
            "account_sensor_forwarded": True,
            "sensor_forwarded": False,
        },
    )
    hass = MagicMock()
    hass.async_create_task = MagicMock(
        side_effect=lambda coro: coro.close() if hasattr(coro, "close") else None
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    with (
        patch.object(mp, "async_setup_platform", AsyncMock(return_value=True)),
        patch.object(
            mp,
            "DEPENDENT_ALEXA_COMPONENTS",
            ["notify", "switch", "sensor", "missing"],
        ),
        patch.object(
            mp, "async_load_platform", MagicMock(return_value="task")
        ) as load_platform,
    ):
        result = await async_setup_entry(hass, entry, MagicMock())

    assert result is True
    # notify (even empty) uses load_platform; missing has KeyError fallback -> 1.
    assert [call.args[1] for call in load_platform.call_args_list] == [
        "notify",
        "missing",
    ]
    assert load_platform.call_count == 2
    for call in load_platform.call_args_list:
        discovered = call.args[3]
        forwarded = call.args[4]
        assert CONF_PASSWORD not in discovered
        assert CONF_PASSWORD not in discovered["config"]
        assert CONF_PASSWORD not in forwarded
    assert entry.data[CONF_PASSWORD] == "secret"  # noqa: S105
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        entry, ["switch"]
    )
    assert runtime["entities"]["switch"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.TimeoutError, TimeoutException])
async def test_async_setup_entry_wraps_forward_timeout(exc):
    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}
    entry.options = {}
    attach_account(entry, {"entities": {"switch": []}})
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=exc())
    with (
        patch.object(mp, "async_setup_platform", AsyncMock(return_value=True)),
        patch.object(mp, "DEPENDENT_ALEXA_COMPONENTS", ["switch"]),
    ):
        with pytest.raises(ConfigEntryNotReady, match="Timeout while loading"):
            await async_setup_entry(hass, entry, MagicMock())


@pytest.mark.asyncio
async def test_async_setup_entry_raises_when_platform_setup_fails():
    entry = MagicMock(data={CONF_EMAIL: EMAIL}, options={})
    with patch.object(mp, "async_setup_platform", AsyncMock(return_value=False)):
        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(MagicMock(), entry, MagicMock())


@pytest.mark.asyncio
async def test_async_unload_entry_removes_entities():
    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL}
    first = SimpleNamespace(async_remove=AsyncMock())
    second = SimpleNamespace(async_remove=AsyncMock())
    attach_account(entry, {"entities": {"media_player": {"a": first, "b": second}}})
    assert await async_unload_entry(MagicMock(), entry) is True
    first.async_remove.assert_awaited_once()
    second.async_remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_init_refreshes_without_api():
    client = _client()
    client.refresh = AsyncMock()
    await client.init({"x": 1})
    client.refresh.assert_awaited_once_with({"x": 1}, skip_api=True)


def test_account_record_platform_entry_and_fallback():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"},
        options={},
    )
    platform_runtime = attach_account(entry, {"marker": "platform"})
    client.platform = SimpleNamespace(config_entry=entry)
    assert client._account_record() is platform_runtime

    with patch.object(
        mp, "get_account_for_entry_or_email", side_effect=KeyError("missing")
    ):
        assert client._account_record() is None

    client.platform = None
    assert client._account_record() is runtime

    client.hass = MagicMock()
    client.hass.config_entries.async_entries.return_value = []
    assert client._account_record() is None


@pytest.mark.asyncio
async def test_added_and_removed_from_hass_register_and_remove_listeners():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client.refresh = AsyncMock()
    unsub = MagicMock()
    coordinator = MagicMock()
    runtime.coordinator = coordinator
    with patch.object(mp, "async_dispatcher_connect", return_value=unsub) as connect:
        await client.async_added_to_hass()

    client.refresh.assert_awaited_once_with(None)
    assert client._listener is unsub
    connect.assert_called_once()
    assert connect.call_args.args[2] == client._handle_event
    coordinator.async_add_listener.assert_called_once_with(client.update)

    await client.async_will_remove_from_hass()
    unsub.assert_called_once()
    coordinator.async_remove_listener.assert_called_once_with(client.update)


@pytest.mark.asyncio
async def test_will_remove_from_hass_calls_listener_and_ignores_missing_coordinator():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._listener = MagicMock()
    coordinator = MagicMock()
    coordinator.async_remove_listener.side_effect = AttributeError
    runtime.coordinator = coordinator
    await client.async_will_remove_from_hass()
    client._listener.assert_called_once_with()
    coordinator.async_remove_listener.assert_called_once_with(client.update)

    client._listener.reset_mock()
    runtime.coordinator = None
    await client.async_will_remove_from_hass()
    client._listener.assert_called_once_with()


@pytest.mark.asyncio
async def test_handle_event_disabled_and_empty_events():
    client = _client()
    client.registry_entry = SimpleNamespace(disabled=True)
    await client._handle_event(
        {"last_called_change": {"serialNumber": SERIAL, "timestamp": 1}}
    )
    assert client._last_called_timestamp is None

    class _EnabledErrorClient(AlexaClient):
        @property
        def enabled(self):
            raise AttributeError("no enabled")

    err_client = _client(cls=_EnabledErrorClient)
    await err_client._handle_event({})
    assert err_client._last_called_timestamp is None

    # Disabled/empty serial events return without scheduling updates.
    enabled = _client()
    await enabled._handle_event({"last_called_change": None})
    enabled.schedule_update_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_handle_event_last_called_change_variants():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._app_device_list = [
        {"serialNumber": "APP"},
        {"serialNumber": "OTHER_APP"},
    ]
    client._update_notify_targets = AsyncMock()
    event = {
        "last_called_change": {
            "serialNumber": SERIAL,
            "timestamp": 100,
            "summary": "hello",
            "response": "world",
        }
    }
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client._handle_event(event)

    assert client._last_called is True
    assert client._last_called_timestamp == 100
    assert client._last_called_summary == "hello"
    assert client._last_called_response == "world"
    client._update_notify_targets.assert_awaited_once()
    client.schedule_update_ha_state.assert_called()
    client.async_schedule_update_ha_state.assert_called_with(force_refresh=True)

    # An app device with a newer timestamp also becomes last called.
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client._handle_event(
            {
                "last_called_change": {
                    "serialNumber": "APP",
                    "timestamp": 101,
                    "summary": "s2",
                    "response": "r2",
                }
            }
        )
    assert client._last_called is True
    assert client._last_called_timestamp == 101
    assert client._update_notify_targets.await_count == 2
    client.async_schedule_update_ha_state.assert_called_with(force_refresh=False)

    # Same timestamp from an app device clears last_called.
    await client._handle_event(
        {
            "last_called_change": {
                "serialNumber": "APP",
                "timestamp": 101,
                "summary": "s2",
                "response": "r2",
            }
        }
    )
    assert client._last_called is False
    assert client._update_notify_targets.await_count == 2

    await client._handle_event(
        {
            "last_called_change": {
                "serialNumber": SERIAL,
                "timestamp": 102,
                "summary": "s3",
                "response": "r3",
            }
        }
    )
    assert client._last_called is True

    await client._handle_event(
        {
            "last_called_change": {
                "serialNumber": "UNKNOWN",
                "timestamp": 103,
                "summary": "s4",
                "response": "r4",
            }
        }
    )
    assert client._last_called is False


@pytest.mark.asyncio
async def test_handle_event_bluetooth_synthesizes_and_clears_session():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_is_muted = True
    client._media_vol_level = 0.4
    client._source_list = [LOCAL_SPEAKER, "Phone"]
    bluetooth_event = {
        "bluetooth_change": {
            "deviceSerialNumber": SERIAL,
            "pairedDeviceList": [
                {
                    "friendlyName": "Phone",
                    "connected": True,
                    "profiles": ["A2DP-SOURCE"],
                },
                {"friendlyName": "Tablet", "connected": False, "profiles": []},
            ],
            "streamingState": "MUSIC",
        }
    }
    await client._handle_event(bluetooth_event)

    assert client.source == "Phone"
    assert client.source_list == [LOCAL_SPEAKER, "Phone"]
    assert client._connected_bluetooth == "Phone"
    assert client._bluetooth_list == ["Phone", "Tablet"]
    assert client._session["mediaId"] == "BluetoothMediaId"
    assert client._session["state"] == "PLAYING"
    assert client._media_player_state == "PLAYING"
    assert client._session["infoText"]["title"] == "Bluetooth"
    assert client._session["infoText"]["subText1"] == "Streaming from Phone"
    assert client.media_image_url is None
    assert client._session["mainArt"]["iconId"] == "bluetooth-art"
    assert client._session["_bluetooth_fallback"] is True
    assert client._session["progress"] == {
        "mediaProgress": None,
        "mediaLength": None,
    }
    assert client._media_pos is None
    assert client._media_duration is None
    for feature in (
        MediaPlayerEntityFeature.SEEK,
        MediaPlayerEntityFeature.SHUFFLE_SET,
        MediaPlayerEntityFeature.REPEAT_SET,
    ):
        assert not (client.supported_features & feature)
    client.schedule_update_ha_state.assert_called()

    # Malformed nested session fields are repaired and NONE state is PAUSED.
    client._session["infoText"] = None
    client._session["miniInfoText"] = "bad"
    client._session["mainArt"] = []
    client._session["miniArt"] = 1
    client._session["progress"] = None
    bluetooth_event["bluetooth_change"]["streamingState"] = "NONE"
    await client._handle_event(bluetooth_event)
    assert client._session["state"] == "PAUSED"
    assert client._media_player_state == "PAUSED"
    assert isinstance(client._session["infoText"], dict)
    assert isinstance(client._session["progress"], dict)
    assert client._session["infoText"]["title"] == "Bluetooth"

    # Disconnecting the only A2DP source clears the synthesized fallback.
    client.refresh = AsyncMock()
    client._player_info = {"state": "PLAYING"}
    disconnect_event = {
        "bluetooth_change": {
            "deviceSerialNumber": SERIAL,
            "pairedDeviceList": [
                {"friendlyName": "Tablet", "connected": False, "profiles": []}
            ],
            "streamingState": "NONE",
        }
    }
    await client._handle_event(disconnect_event)
    assert client._session is None
    assert client._player_info is None
    assert client.supported_features == SUPPORT_ALEXA
    client.refresh.assert_awaited_once_with(no_throttle=True)

    # Another bluetooth event without a fallback session does nothing extra.
    client.refresh.reset_mock()
    await client._handle_event(disconnect_event)
    client.refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_event_player_state_audio_play_and_interrupt():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_title = "Old title"
    client._media_player_state = "PLAYING"
    shuffle_repeat = (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    client._attr_supported_features = (
        mp.SUPPORT_ALEXA & ~shuffle_repeat & ~MediaPlayerEntityFeature.NEXT_TRACK
    )
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature(0)

    with patch.object(mp.asyncio, "sleep", AsyncMock()) as sleep:
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "INTERRUPTED",
                }
            }
        )
    assert client._media_title is None
    assert client._media_player_state == "IDLE"
    assert client._attr_supported_features == mp.SUPPORT_ALEXA & ~shuffle_repeat
    sleep.assert_awaited_once_with(2)
    client.async_update.assert_awaited_once()

    client.async_update.reset_mock()
    with patch.object(mp.asyncio, "sleep", AsyncMock()) as sleep:
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "PLAYING",
                }
            }
        )
    assert client._media_player_state == "PLAYING"
    sleep.assert_awaited_once_with(2)
    client.async_update.assert_awaited_once()

    client._attr_supported_features = (
        mp.SUPPORT_ALEXA & ~shuffle_repeat & ~MediaPlayerEntityFeature.SEEK
    )
    client._push_shuffle_repeat_features = shuffle_repeat
    with patch.object(mp.asyncio, "sleep", AsyncMock()):
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "INTERRUPTED",
                }
            }
        )
    assert client._attr_supported_features == mp.SUPPORT_ALEXA


@pytest.mark.asyncio
async def test_handle_event_audio_player_media_reference_success_and_cancel():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login

    async def _finish_wait(_delay):
        client._player_info = {"state": "PLAYING"}

    with patch.object(mp.asyncio, "sleep", side_effect=_finish_wait):
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "PLAYING",
                    "mediaReferenceId": "media-1",
                }
            }
        )
    assert client._waiting_media_id == "media-1"
    client.async_update.assert_awaited_once()

    # If the waiting media id changes while waiting, stop handling the event.
    client2 = _client(hass=hass)
    runtime["login_obj"] = client2._login
    client2.async_update = AsyncMock()

    async def _cancel_wait(_delay):
        client2._waiting_media_id = "other"

    with patch.object(mp.asyncio, "sleep", side_effect=_cancel_wait):
        await client2._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "PLAYING",
                    "mediaReferenceId": "media-2",
                }
            }
        )
    assert client2._waiting_media_id == "other"
    client2.async_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_event_player_state_media_volume_connection_and_refresh():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    runtime["websocket_commands"] = {"SOME_COMMAND": 1}

    # volumeSetting without a session still updates volume level.
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "volumeSetting": 50,
            }
        }
    )
    assert client.volume_level == pytest.approx(0.5)
    assert client.is_volume_muted is False
    client.async_update.assert_awaited_once()
    client.async_update.reset_mock()

    # volumeSetting with a session updates session volume/muted and refreshes
    # because PUSH_AUDIO_PLAYER_STATE is not in websocket_commands.
    client._session = {"mediaId": "queue:1"}
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "volumeSetting": 70,
                "isMuted": True,
            }
        }
    )
    assert client._session["volume"] == {"volume": 70, "muted": True}
    assert client.is_volume_muted is True
    assert client.volume_level == pytest.approx(0.7)
    client.async_update.assert_awaited_once()
    client.async_update.reset_mock()

    # Push command present stops the extra forced refresh.
    runtime["websocket_commands"] = {"PUSH_AUDIO_PLAYER_STATE": 1}
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "volumeSetting": 30,
            }
        }
    )
    client.async_update.assert_not_awaited()
    client.async_update.reset_mock()

    # mediaReferenceId-only player state triggers async_update.
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "mediaReferenceId": "queue:2",
            }
        }
    )
    client.async_update.assert_awaited_once()
    client.async_update.reset_mock()

    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "dopplerConnectionState": "OFFLINE",
            }
        }
    )
    assert client.available is False
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "dopplerConnectionState": "ONLINE",
            }
        }
    )
    assert client.available is True


@pytest.mark.asyncio
async def test_handle_event_queue_state_repeat_and_shuffle():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature(0)

    async def _send(queue_state):
        await client._handle_event(
            {
                "queue_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    **queue_state,
                }
            }
        )

    await _send({"trackOrderChanged": False, "loopMode": "LOOP_QUEUE"})
    assert client.repeat_state is True
    assert client.repeat == RepeatMode.ALL
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET

    await _send({"trackOrderChanged": False, "loopMode": "LOOP_OFF"})
    assert client.repeat_state is False
    assert client.repeat == RepeatMode.OFF

    await _send({"playBackOrder": "SHUFFLE_ALL"})
    assert client.shuffle is True
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._push_shuffle_repeat_features == (
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )

    await _send({"playBackOrder": "NORMAL"})
    assert client.shuffle is False

    # Queue state for another device is ignored.
    client._repeat = None
    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": "OTHER"},
                "trackOrderChanged": False,
                "loopMode": "LOOP_QUEUE",
            }
        }
    )
    assert client.repeat_state is None


@pytest.mark.asyncio
async def test_handle_event_now_playing_waiting_media_and_cluster_dispatch():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass, available=False)
    runtime["login_obj"] = client._login
    client._waiting_media_id = "media-1"
    client._cluster_members = ["MEMBER1", "MEMBER2"]

    with patch.object(mp, "async_dispatcher_send", MagicMock()) as send:
        await client._handle_event(
            {
                "now_playing": {
                    "update": {
                        "update": {
                            "nowPlayingData": {
                                "mediaId": "media-1",
                                "playerState": "PLAYING",
                                "progress": {
                                    "mediaLength": 120000,
                                    "mediaProgress": 5000,
                                },
                                "mainArt": {"fullUrl": "http://art"},
                                "volume": {"muted": False, "volume": 30},
                            }
                        }
                    }
                }
            }
        )

    info = client._player_info
    assert info["state"] == "PLAYING"
    assert info["progress"]["mediaLength"] == 120
    assert info["progress"]["mediaProgress"] == 5
    assert info["mainArt"]["url"] == "http://art"
    assert info["last_update"] is not None
    assert client._available is True
    client.schedule_update_ha_state.assert_called()
    assert send.call_count == 2
    for call, member in zip(send.call_args_list, ["MEMBER1", "MEMBER2"]):
        payload = call.args[2]["parent_state"]
        assert payload["dopplerId"] == {
            "deviceSerialNumber": member,
            "parentSerialNumber": SERIAL,
        }
        assert payload["volume"] is None

    # Missing mainArt is created and gets an explicit None url.
    client._waiting_media_id = "media-2"
    with patch.object(mp, "async_dispatcher_send", MagicMock()) as send:
        await client._handle_event(
            {
                "now_playing": {
                    "update": {
                        "update": {
                            "nowPlayingData": {
                                "mediaId": "media-2",
                                "mainArt": None,
                            }
                        }
                    }
                }
            }
        )
    assert client._player_info["mainArt"] == {"url": None}
    assert send.call_count == 2


@pytest.mark.asyncio
async def test_grouped_queue_state_updates_group_view_without_native_overwrite():
    """Queue pushes while grouped keep member-native modes and features separate."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._remember_native_modes()
    client._playing_parent = MagicMock()
    client._group_shuffle_repeat_features = MediaPlayerEntityFeature(0)
    client._attr_supported_features = SUPPORT_ALEXA

    async def _send(queue_state):
        await client._handle_event(
            {
                "queue_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    **queue_state,
                }
            }
        )

    await _send({"trackOrderChanged": False, "loopMode": "LOOP_QUEUE"})
    await _send({"playBackOrder": "SHUFFLE_ALL"})
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._group_shuffle_repeat_features == (
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._shuffle is True
    assert client._native_repeat is False
    assert client._native_attr_repeat == RepeatMode.OFF
    assert client._native_shuffle is False

    client._group_shuffle_repeat_features = None
    client._playing_parent = MagicMock()
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature(0)
    await _send({"trackOrderChanged": False, "loopMode": "LOOP_QUEUE"})
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature(0)
    assert client._native_repeat is False
    client._group_shuffle_repeat_features = None
    await _send({"playBackOrder": "SHUFFLE_ALL"})
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature(0)
    assert client._native_shuffle is False


@pytest.mark.asyncio
async def test_handle_event_parent_state_sets_and_clears_playing_parent():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    parent = _client(serial="PARENT", hass=hass)
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._media_is_muted = True
    client._media_vol_level = 0.25
    client._cluster_members = ["MEMBER"]

    with patch.object(mp, "async_dispatcher_send", MagicMock()) as send:
        await client._handle_event(
            {
                "parent_state": {
                    "dopplerId": {
                        "deviceSerialNumber": SERIAL,
                        "parentSerialNumber": "PARENT",
                    },
                    "state": "PLAYING",
                    "infoText": {"title": "Parent song"},
                }
            }
        )

    assert client._playing_parent is parent
    assert client._media_title == "Parent song"
    assert client._player_info["volume"] == {
        "muted": True,
        "volume": 0.25,
    }
    assert client.supported_features == SUPPORT_ALEXA
    assert send.call_count == 1

    # A paused parent with its own volume clears _playing_parent.
    await client._handle_event(
        {
            "parent_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "state": "PAUSED",
                "volume": {"muted": False, "volume": 0.6},
            }
        }
    )
    assert client._playing_parent is None
    assert client._media_is_muted is False
    assert client.volume_level == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_handle_event_push_activity_refreshes_when_active():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_player_state = "PLAYING"
    with patch.object(mp.asyncio, "sleep", AsyncMock()) as sleep:
        await client._handle_event({"push_activity": {"key": {"serialNumber": SERIAL}}})
    sleep.assert_awaited_once_with(2)
    client.async_update.assert_awaited_once()

    client.async_update.reset_mock()
    client._available = False
    with patch.object(mp.asyncio, "sleep", AsyncMock()) as sleep:
        await client._handle_event(
            {"push_activity": {"key": {"serialNumber": "OTHER"}}}
        )
    sleep.assert_not_awaited()
    client.async_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_device_metadata_skip_api_and_bt_sources():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    device = _device(
        capabilities=["MUSIC_SKILL", "PAIR_BT_SOURCE"],
        bluetooth_state={
            "pairedDeviceList": [
                {
                    "friendlyName": "Phone",
                    "connected": True,
                    "profiles": ["A2DP-SOURCE"],
                },
                {"friendlyName": "Tablet", "connected": False, "profiles": []},
            ]
        },
    )
    device.pop("deviceTypeFriendlyName")
    client._source_list = [LOCAL_SPEAKER, "Phone"]
    await client.refresh(device, skip_api=True)

    assert client.source == "Phone"
    assert client.source_list == [LOCAL_SPEAKER, "Phone"]
    assert client._connected_bluetooth == "Phone"
    assert client._bluetooth_list == ["Phone", "Tablet"]
    assert client.device_name == "Living room"
    assert client.device_family == "ECHO"
    assert client._locale == "en-US"
    assert client._timezone == "UTC"
    assert client._dnd is None
    assert client._authenticated is True
    assert client._customer_email == EMAIL
    client.schedule_update_ha_state.assert_called()


@pytest.mark.asyncio
async def test_refresh_updates_device_registry_metadata_and_handles_errors():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    entry = MagicMock(id="device-id", model="Old", model_id="Old", hw_version=None)
    client.device_entry = entry
    registry = MagicMock()
    updated_entry = MagicMock()
    registry.async_update_device.return_value = updated_entry
    device = _device()  # model Echo (Gen3), model_id A3S5BH2HU6VAYF
    with patch.object(mp.dr, "async_get", return_value=registry):
        await client.refresh(device, skip_api=True)

    registry.async_update_device.assert_called_once()
    assert registry.async_update_device.call_args.args[0] == "device-id"
    metadata = registry.async_update_device.call_args.kwargs
    assert metadata["model"] == "Echo"
    assert metadata["hw_version"] == "3rd Gen"
    assert client.device_entry is updated_entry

    # Failure updating the registry is logged and swallowed.
    client.device_entry = entry
    registry = MagicMock()
    registry.async_update_device.side_effect = KeyError("boom")
    with (
        patch.object(mp.dr, "async_get", return_value=registry),
        patch.object(mp._LOGGER, "debug") as debug,
    ):
        await client.refresh(device, skip_api=True)
    registry.async_update_device.assert_called_once()
    assert any(
        "Unable to update device registry metadata" in str(call.args[0])
        for call in debug.call_args_list
    )


@pytest.mark.asyncio
async def test_refresh_offline_clears_media_and_schedules():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_title = "Song"
    client._media_artist = "Artist"
    client._media_album_name = "Album"
    client._media_image_url = "http://art"
    client._media_pos = 10
    client._media_duration = 100
    client._media_player_state = "PLAYING"
    client._media_is_muted = True
    await client.refresh(_device(online=False), skip_api=True)
    assert client.available is False
    assert client.state == STATE_UNAVAILABLE
    assert client._media_title is None
    assert client._media_artist is None
    assert client._media_album_name is None
    assert client._media_image_url is None
    assert client._media_pos is None
    assert client._media_duration is None
    assert client._media_player_state == "IDLE"
    assert client._media_is_muted is False
    assert client.supported_features == SUPPORT_ALEXA
    client.schedule_update_ha_state.assert_called()


@pytest.mark.asyncio
async def test_refresh_updates_last_called_and_notify_targets():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    runtime["last_called"] = {
        "serialNumber": SERIAL,
        "timestamp": 777,
        "summary": "hello",
        "response": "world",
    }
    client._update_notify_targets = AsyncMock()
    await client.refresh(_device(), skip_api=True)
    assert client._last_called is True
    assert client._last_called_timestamp == 777
    assert client._last_called_summary == "hello"
    assert client._last_called_response == "world"
    client._update_notify_targets.assert_awaited_once()

    client._update_notify_targets.reset_mock()
    await client.refresh(_device(), skip_api=True)
    client._update_notify_targets.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_playing_parent_session_and_lemur_volume():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    parent = _client(serial="PARENT", hass=hass)
    parent._available = True
    parent._media_player_state = "PLAYING"
    parent._session = {
        "mediaId": "queue:1",
        "state": "PLAYING",
        "infoText": {"title": "Parent song", "subText1": "Artist"},
        "lemurVolume": {"memberVolume": {SERIAL: {"muted": False, "volume": 33}}},
    }
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    client._cluster_members = ["MEMBER"]
    client._session = {"mediaId": "old"}
    device = _device(parentClusters=["PARENT"], clusterMembers=["MEMBER"])
    await client.refresh(device, skip_api=False)

    assert client._playing_parent is parent
    assert client._session["dopplerId"] == {
        "deviceSerialNumber": SERIAL,
        "parentSerialNumber": "PARENT",
    }
    assert client._session["volume"] == {"muted": False, "volume": 33}
    assert client._media_title == "Parent song"
    assert client.volume_level == pytest.approx(0.33)
    assert client._player_info is None


@pytest.mark.asyncio
async def test_refresh_parent_session_propagates_native_capabilities():
    """A group view inherits the parent but keeps and restores its own state."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._remember_native_modes()
    parent = _client(serial="PARENT", hass=hass)
    parent._available = True
    parent._media_player_state = "PLAYING"
    parent._push_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    parent._shuffle = True
    parent._repeat = True
    parent._attr_repeat = RepeatMode.ALL
    parent._session = {
        "mediaId": "queue:1",
        "state": "PLAYING",
        "transport": {"repeat": "HIDDEN", "shuffle": "HIDDEN"},
    }
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    device = _device(parentClusters=["PARENT"])

    await client.refresh(device, skip_api=False)

    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert not client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client._shuffle is True
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_shuffle is False
    assert client._native_repeat is True
    assert client._native_attr_repeat == RepeatMode.ALL

    parent._shuffle = False
    parent._repeat = False
    parent._attr_repeat = RepeatMode.OFF
    await client.refresh(device, skip_api=False)
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._shuffle is False
    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF
    assert client._native_shuffle is False
    assert client._native_repeat is True
    assert client._native_attr_repeat == RepeatMode.ALL

    parent._media_player_state = "IDLE"
    client._player_info = {"state": "IDLE"}
    await client.refresh(device, skip_api=False)
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._group_shuffle_repeat_features is None
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client._shuffle is False
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL


@pytest.mark.asyncio
async def test_group_command_before_first_refresh_keeps_native_modes():
    """A command after parent_state but before the first group refresh cannot corrupt native state."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._remember_native_modes()
    parent = _client(serial="PARENT", hass=hass)
    parent._available = True
    parent._media_player_state = "PLAYING"
    parent._push_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    parent._shuffle = True
    parent._repeat = True
    parent._attr_repeat = RepeatMode.ALL
    parent._session = {
        "mediaId": "queue:1",
        "state": "PLAYING",
        "transport": {"repeat": "HIDDEN", "shuffle": "HIDDEN"},
    }
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    device = _device(parentClusters=["PARENT"])

    await client._handle_event(
        {
            "parent_state": {
                "dopplerId": {
                    "deviceSerialNumber": SERIAL,
                    "parentSerialNumber": "PARENT",
                },
                "state": "PLAYING",
            }
        }
    )
    assert client._playing_parent is parent
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = MagicMock()
    switch.schedule_update_ha_state = MagicMock()
    await switch.async_turn_on()
    assert parent._repeat is True
    assert client._repeat is True
    assert client._native_repeat is False
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_attr_repeat == RepeatMode.OFF
    parent.schedule_update_ha_state.assert_called()
    client.schedule_update_ha_state.assert_called()

    await client.refresh(device, skip_api=False)
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_repeat is False
    assert client._native_attr_repeat == RepeatMode.OFF

    parent._media_player_state = "IDLE"
    client._player_info = {"state": "IDLE"}
    await client.refresh(device, skip_api=False)
    assert client._group_shuffle_repeat_features is None
    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET


@pytest.mark.asyncio
@pytest.mark.parametrize("with_transport", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_refresh_paused_parent_copy_preserves_native_state(
    with_transport, nested
):
    """A paused/nested parent copy renders its view without touching native state."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._remember_native_modes()
    parent = _client(serial="PARENT", hass=hass)
    parent._available = True
    parent._media_player_state = "PAUSED"
    if nested:
        parent._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
        parent._group_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    else:
        parent._push_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    parent._shuffle = True
    parent._repeat = False
    parent._attr_repeat = RepeatMode.OFF
    parent._session = {
        "mediaId": "queue:1",
        "state": "PAUSED",
        "transport": {"repeat": "SELECTED", "shuffle": "SELECTED"},
    }
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    client._player_info = {
        "state": "PAUSED",
        "dopplerId": {
            "deviceSerialNumber": SERIAL,
            "parentSerialNumber": "PARENT",
        },
    }
    if with_transport:
        client._player_info["transport"] = {
            "repeat": "SELECTED",
            "shuffle": "SELECTED",
            "next": "ENABLED",
            "previous": "ENABLED",
            "seekForward": "ENABLED",
            "seekBackward": "ENABLED",
        }
    device = _device(parentClusters=["PARENT"])

    await client.refresh(device, skip_api=False)

    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert not client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client._shuffle is True
    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF
    assert client._native_shuffle is False
    assert client._native_repeat is True
    assert client._native_attr_repeat == RepeatMode.ALL

    parent._media_player_state = "IDLE"
    client._player_info = {"state": "IDLE"}
    await client.refresh(device, skip_api=False)
    assert client._group_shuffle_repeat_features is None
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._shuffle is False
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL


@pytest.mark.asyncio
async def test_interrupted_bluetooth_early_return_hides_restricted_features():
    """INTERRUPTED hides Bluetooth-restricted controls before an early return."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            }
        ],
        "streamingState": "MUSIC",
    }
    client._push_shuffle_repeat_features = (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    client._attr_supported_features = SUPPORT_ALEXA

    async def _cancel_wait(_delay):
        client._waiting_media_id = "changed"

    with patch.object(mp.asyncio, "sleep", side_effect=_cancel_wait):
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "audioPlayerState": "INTERRUPTED",
                    "mediaReferenceId": "stale",
                }
            }
        )

    restricted = (
        MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert not client.supported_features & restricted
    client.async_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_state_during_bluetooth_keeps_restricted_features_hidden():
    """Queue pushes while Bluetooth plays cannot re-advertise hidden controls."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._attr_supported_features = SUPPORT_ALEXA
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            }
        ],
        "streamingState": "MUSIC",
    }

    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "trackOrderChanged": False,
                "loopMode": "LOOP_QUEUE",
            }
        }
    )
    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "playBackOrder": "SHUFFLE_ALL",
            }
        }
    )

    restricted = (
        MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert not client.supported_features & restricted


@pytest.mark.asyncio
async def test_bluetooth_disconnect_restores_snapshot_on_empty_api_poll():
    """A disconnect cleanup preserves the snapshot before an early API return."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._session = {
        "mediaId": "BluetoothMediaId",
        "_bluetooth_fallback": True,
    }
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": None}})

    await client._handle_event(
        {
            "bluetooth_change": {
                "deviceSerialNumber": SERIAL,
                "pairedDeviceList": [],
                "streamingState": "NONE",
            }
        }
    )

    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client.supported_features & MediaPlayerEntityFeature.SEEK
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET


@pytest.mark.asyncio
async def test_empty_api_poll_after_bluetooth_restriction_restores_snapshot():
    """An early API return restores snapshot bits after Bluetooth ends."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    restricted = (
        MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
    )
    client._attr_supported_features = SUPPORT_ALEXA & ~restricted
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": None}})

    await client.refresh(_device(), skip_api=False, no_throttle=True)

    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client.supported_features & MediaPlayerEntityFeature.SEEK
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET


@pytest.mark.asyncio
async def test_paused_group_queue_state_keeps_native_snapshot_separate():
    """Queue pushes for a paused group update its view, not native state."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    parent = _client(serial="PARENT", hass=hass)
    parent._media_player_state = "PAUSED"
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    client._player_info = {"dopplerId": {"parentSerialNumber": "PARENT"}}
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._remember_native_modes()

    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "playBackOrder": "SHUFFLE_ALL",
            }
        }
    )

    assert client._group_shuffle_repeat_features == (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client._shuffle is True
    assert client._native_shuffle is False


def test_get_current_group_members_skips_broken_candidates():
    """Broken candidate players are ignored while resolving current members."""
    client = _client()
    broken = SimpleNamespace(
        _get_group_command_targets=MagicMock(side_effect=AttributeError)
    )
    unrelated = SimpleNamespace(_get_group_command_targets=lambda: [SimpleNamespace()])
    owner = MagicMock()

    assert client._get_current_group_members(owner, [broken, unrelated]) == []


def test_group_modes_for_session_guards():
    """Missing hass or an unavailable/idle parent yields no inherited modes."""
    session = {
        "playerInfo": {
            "dopplerId": {"parentSerialNumber": "PARENT"},
        }
    }
    client = _client(hass=None)
    client._parent_clusters = ["PARENT"]
    assert client._get_group_modes_for_session(session) is None

    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._parent_clusters = ["PARENT"]
    assert client._get_group_modes_for_session(session) is None
    parent = _client(serial="PARENT", hass=hass)
    parent._media_player_state = "IDLE"
    runtime["entities"]["media_player"]["PARENT"] = parent
    assert client._get_group_modes_for_session(session) is None


@pytest.mark.asyncio
async def test_queue_after_parent_idle_updates_native_snapshot():
    """A native queue push after parent_state idle is not lost on refresh."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._remember_native_modes()
    client._group_shuffle_repeat_features = MediaPlayerEntityFeature(0)
    client._group_view_active = True
    client._shuffle = True

    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "trackOrderChanged": False,
                "loopMode": "LOOP_QUEUE",
            }
        }
    )
    assert client._shuffle is False
    assert client._native_shuffle is False
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_repeat is True
    assert client._native_attr_repeat == RepeatMode.ALL

    client._group_shuffle_repeat_features = MediaPlayerEntityFeature(0)
    client._group_view_active = True
    client._repeat = False
    await client._handle_event(
        {
            "queue_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "playBackOrder": "SHUFFLE_ALL",
            }
        }
    )
    assert client._repeat is True
    assert client._native_repeat is True
    assert client._shuffle is True
    assert client._native_shuffle is True

    client._player_info = {"state": "IDLE"}
    await client.refresh(_device(), skip_api=False)
    assert client._group_shuffle_repeat_features is None
    assert client._group_view_active is False
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET


@pytest.mark.asyncio
async def test_skip_api_refresh_preserves_navigation_restrictions():
    """Metadata-only refresh keeps existing navigation restrictions."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    navigation = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )
    client._attr_supported_features = (
        SUPPORT_ALEXA
        & ~navigation
        & ~MediaPlayerEntityFeature.SHUFFLE_SET
        & ~MediaPlayerEntityFeature.REPEAT_SET
    )
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET

    await client.refresh(_device(), skip_api=True)

    assert not client.supported_features & navigation
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET


@pytest.mark.asyncio
async def test_inventory_refresh_clears_former_playing_parent():
    """An inventory parent removal invalidates the cached playing parent."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    parent = _client(serial="PARENT", hass=hass)
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._playing_parent = parent
    client._parent_clusters = ["PARENT"]
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._remember_native_modes()
    client._group_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    client._group_view_active = True
    client._shuffle = True
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._attr_supported_features = SUPPORT_ALEXA

    await client.refresh(_device(parentClusters=[]), skip_api=True)

    assert client._playing_parent is None
    assert client._get_group_command_targets() == [client]
    assert client._group_view_active is False
    assert client._group_shuffle_repeat_features is None
    assert client._shuffle is False
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET

    # A paused group view with no playing parent also clears on skip_api.
    client._group_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    client._group_view_active = True
    client._shuffle = True
    client._native_shuffle = False
    await client.refresh(_device(parentClusters=[]), skip_api=True)
    assert client._group_view_active is False
    assert client._group_shuffle_repeat_features is None
    assert client._shuffle is False


@pytest.mark.asyncio
async def test_group_switch_updates_all_current_members_and_syncs_login():
    """A group command updates every current member and syncs the owner's login."""
    hass, runtime = _hass_with_account()
    root = _client(serial="GROUP", hass=hass)
    member = _client(serial="MEMBER", hass=hass)
    sibling = _client(serial="SIBLING", hass=hass)
    for player in (root, member, sibling):
        runtime["entities"]["media_player"][player.device_serial_number] = player
    runtime["login_obj"] = member._login
    member._playing_parent = root
    sibling._playing_parent = root
    root.check_login_changes = MagicMock()
    member.schedule_update_ha_state = MagicMock()
    sibling.schedule_update_ha_state = MagicMock()
    switch = RepeatSwitch(member)
    switch._attr_name = "repeat"
    switch.alexa_api = MagicMock()
    switch.schedule_update_ha_state = MagicMock()

    with patch.object(mp, "async_dispatcher_send") as dispatch:
        await switch.async_turn_on()

    root.check_login_changes.assert_called_once()
    assert root.repeat_state is True
    assert member.repeat_state is True
    assert sibling.repeat_state is True
    assert dispatch.call_args.args[2] == {
        "group_mode_change": {
            "function": "repeat",
            "serials": ["GROUP", "MEMBER", "SIBLING"],
        }
    }
    assert member.repeat == RepeatMode.ALL
    assert sibling.repeat == RepeatMode.ALL
    sibling.schedule_update_ha_state.assert_called()


@pytest.mark.asyncio
async def test_parent_state_command_then_idle_restores_native_modes():
    """A grouped command before the first refresh cannot survive leaving."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._shuffle = False
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._remember_native_modes()
    parent = _client(serial="PARENT", hass=hass)
    parent._available = True
    parent._media_player_state = "PLAYING"
    parent._shuffle = True
    parent._repeat = True
    parent._attr_repeat = RepeatMode.ALL
    parent._push_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    parent._session = {"mediaId": "queue:1", "state": "PLAYING"}
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    device = _device(parentClusters=["PARENT"])
    await client._handle_event(
        {
            "parent_state": {
                "dopplerId": {
                    "deviceSerialNumber": SERIAL,
                    "parentSerialNumber": "PARENT",
                },
                "state": "PLAYING",
            }
        }
    )
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = MagicMock()
    switch.schedule_update_ha_state = MagicMock()
    await switch.async_turn_on()
    assert client._repeat is True
    assert client._native_repeat is False
    assert client._group_view_active is True

    parent._media_player_state = "IDLE"
    client._player_info = {"state": "IDLE"}
    await client.refresh(device, skip_api=False)
    assert client._group_view_active is False
    assert client._group_shuffle_repeat_features is None
    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF


@pytest.mark.asyncio
async def test_stale_parent_derived_payload_does_not_overwrite_native_state():
    """A cached former-parent payload is not parsed as native transport."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._shuffle = False
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._remember_native_modes()
    parent = _client(serial="PARENT", hass=hass)
    parent._media_player_state = "IDLE"
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._parent_clusters = ["PARENT"]
    client._player_info = {
        "state": "PLAYING",
        "dopplerId": {"parentSerialNumber": "PARENT"},
        "transport": {
            "repeat": "HIDDEN",
            "shuffle": "HIDDEN",
            "next": "ENABLED",
        },
    }

    await client.refresh(_device(parentClusters=["PARENT"]), skip_api=False)

    assert client._push_shuffle_repeat_features == MediaPlayerEntityFeature.REPEAT_SET
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_repeat is True
    assert client._native_attr_repeat == RepeatMode.ALL

    client._player_info = {"state": "IDLE"}
    await client.refresh(_device(parentClusters=["PARENT"]), skip_api=False)
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL


@pytest.mark.asyncio
async def test_refresh_multiple_playing_parents_warns(caplog):
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    for serial in ("PARENT1", "PARENT2"):
        parent = _client(serial=serial, hass=hass)
        parent._media_player_state = "PLAYING"
        parent._session = {"state": "PLAYING", "volume": {"volume": 20}}
        runtime["entities"]["media_player"][serial] = parent
    client._parent_clusters = ["PARENT1", "PARENT2"]
    device = _device(parentClusters=["PARENT1", "PARENT2"])
    import logging

    with caplog.at_level(logging.WARNING):
        await client.refresh(device, skip_api=False)

    assert "Found multiple playing parents" in caplog.text


@pytest.mark.asyncio
async def test_refresh_uses_existing_player_info_and_api_fallback():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login

    # Existing player info is reused and gets the session volume copied in.
    client._player_info = {
        "state": "PLAYING",
        "infoText": {"title": "Cached"},
    }
    client._session = {"volume": {"muted": False, "volume": 0.5}}
    await client.refresh(_device(), skip_api=False)
    assert client._session["infoText"]["title"] == "Cached"
    assert client._session["volume"] == {"muted": False, "volume": 0.5}
    client.alexa_api.get_state.assert_not_called()

    # Without cached player info, the API is called.
    client._player_info = None
    client._session = None
    client._shuffle = True
    client._repeat = True

    async def _get_state():
        return {
            "playerInfo": {
                "state": "PAUSED",
                "infoText": {"title": "API song"},
                "transport": {
                    "next": "ENABLED",
                    "previous": "DISABLED",
                    "shuffle": "SELECTED",
                    "repeat": "HIDDEN",
                    "seekForward": "HIDDEN",
                    "seekBackward": "ENABLED",
                },
            }
        }

    client.alexa_api.get_state = AsyncMock(side_effect=_get_state)
    await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert client._media_title == "API song"
    assert client._media_player_state == "PAUSED"
    assert client.shuffle is True
    assert client.repeat_state is True
    assert client.supported_features & MediaPlayerEntityFeature.NEXT_TRACK
    assert not (client.supported_features & MediaPlayerEntityFeature.PREVIOUS_TRACK)
    assert not (client.supported_features & MediaPlayerEntityFeature.SEEK)
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    client.alexa_api.get_state.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_refresh_api_missing_state_returns_without_update():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login

    async def _get_state():
        return {"playerInfo": {"state": None}}

    client.alexa_api.get_state = AsyncMock(side_effect=_get_state)
    client._media_title = "Keep me"
    await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert client._media_title == "Keep me"
    client.schedule_update_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_empty_or_failed_read_preserves_retained_navigation():
    """Empty and failed API reads keep the retained session's nav restrictions."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    nav = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )
    client._attr_supported_features = SUPPORT_ALEXA & ~nav
    client._session = {"mediaId": "Song", "state": "PAUSED"}
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": None}})

    await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert not client.supported_features & nav

    client._api_get_state = AsyncMock(side_effect=RuntimeError("read failed"))
    with pytest.raises(RuntimeError, match="read failed"):
        await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert not client.supported_features & nav

    client._player_info = {"state": "PLAYING"}
    await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert client.supported_features & nav == nav


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_error", [False, True])
async def test_refresh_failed_read_keeps_bluetooth_navigation_restriction(
    raise_error,
):
    """An empty or failed read does not undo an active Bluetooth restriction."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._attr_supported_features = SUPPORT_ALEXA
    client._session = {"mediaId": "Song", "state": "PAUSED"}
    device = _device(
        bluetooth_state={
            "pairedDeviceList": [{"connected": True, "profiles": ["A2DP-SOURCE"]}]
        }
    )
    if raise_error:
        client._api_get_state = AsyncMock(side_effect=RuntimeError("read failed"))
        with pytest.raises(RuntimeError, match="read failed"):
            await client.refresh(device, skip_api=False, no_throttle=True)
    else:
        client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": None}})
        await client.refresh(device, skip_api=False, no_throttle=True)
    assert not client.supported_features & MediaPlayerEntityFeature.SEEK


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_error", [False, True])
async def test_older_refresh_does_not_overwrite_newer_navigation(raise_error):
    """A failed older read cannot restore navigation bits over a newer session."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    nav = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )
    client._attr_supported_features = SUPPORT_ALEXA
    old_session = {"mediaId": "old", "state": "PAUSED"}
    client._session = old_session

    async def _read(*_args, **_kwargs):
        client._session = {"mediaId": "new", "state": "PLAYING"}
        client._attr_supported_features = SUPPORT_ALEXA & ~nav
        if raise_error:
            raise RuntimeError("read failed")
        return {"playerInfo": {"state": None}}

    client._api_get_state = AsyncMock(side_effect=_read)
    if raise_error:
        with pytest.raises(RuntimeError, match="read failed"):
            await client.refresh(_device(), skip_api=False, no_throttle=True)
    else:
        await client.refresh(_device(), skip_api=False, no_throttle=True)
    assert not client.supported_features & nav


@pytest.mark.asyncio
async def test_refresh_push_transport_selected_and_hidden():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._player_info = {
        "state": "PLAYING",
        "infoText": {"title": "Push"},
        "transport": {
            "next": "ENABLED",
            "previous": "DISABLED",
            "shuffle": "SELECTED",
            "repeat": "ENABLED",
            "seekForward": "HIDDEN",
            "seekBackward": "ENABLED",
        },
    }
    await client.refresh(_device(), skip_api=False)
    assert client.shuffle is True
    assert client.repeat_state is False
    assert client.repeat == RepeatMode.OFF
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not (client.supported_features & MediaPlayerEntityFeature.PREVIOUS_TRACK)
    assert not (client.supported_features & MediaPlayerEntityFeature.SEEK)
    assert client._media_title == "Push"


@pytest.mark.asyncio
async def test_refresh_push_transport_missing_keys_disables_modes():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._player_info = {
        "state": "IDLE",
        "infoText": {"title": "Push"},
        "transport": {"next": None, "repeat": "DISABLED"},
    }
    await client.refresh(_device(), skip_api=False)
    assert client.shuffle is None
    assert client.repeat_state is None
    assert client.repeat == RepeatMode.OFF
    assert not (client.supported_features & MediaPlayerEntityFeature.NEXT_TRACK)
    assert not (client.supported_features & MediaPlayerEntityFeature.REPEAT_SET)
    assert client.supported_features & MediaPlayerEntityFeature.PLAY


@pytest.mark.asyncio
async def test_refresh_lemur_session_dispatches_member_volumes_and_updates():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._player_info = {
        "state": "PLAYING",
        "infoText": {"title": "Group song"},
        "isPlayingInLemur": True,
        "lemurVolume": {"memberVolume": {"MEMBER1": {"volume": 20}}},
    }
    member = _client(serial="MEMBER1", hass=hass)
    member._available = True
    member.async_update = MagicMock(return_value="member-update")
    offline = _client(serial="OFFLINE", hass=hass)
    offline._available = False
    offline.async_update = MagicMock()
    runtime["entities"]["media_player"]["MEMBER1"] = member
    runtime["entities"]["media_player"]["OFFLINE"] = offline
    runtime["http2"] = None
    with (
        patch.object(mp, "async_dispatcher_send", MagicMock()) as send,
        patch.object(mp.asyncio, "gather", MagicMock()) as gather,
    ):
        await client.refresh(
            _device(clusterMembers=["MEMBER1", "MISSING", "OFFLINE"]),
            skip_api=False,
        )

    sent = [call.args[2]["parent_state"] for call in send.call_args_list]
    assert [payload["dopplerId"]["deviceSerialNumber"] for payload in sent] == [
        "MEMBER1",
        "MISSING",
        "OFFLINE",
    ]
    assert sent[0]["volume"] == {"volume": 20}
    # Only the existing, available member is passed to the gather helper.
    gather.assert_called_once_with("member-update")
    member.async_update.assert_called_once_with()
    offline.async_update.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_non_lemur_volume_forms():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    # lemur composite volume as fractional and >1 levels.
    client._player_info = {
        "state": "PLAYING",
        "lemurVolume": {"compositeVolume": {"muted": True, "volume": 0.4}},
    }
    await client.refresh(_device(), skip_api=False)
    assert client.volume_level == pytest.approx(0.4)
    assert client.is_volume_muted is True

    client._player_info = {
        "state": "PLAYING",
        "lemurVolume": {"compositeVolume": {"volume": 80}},
    }
    await client.refresh(_device(), skip_api=False)
    assert client.volume_level == pytest.approx(0.8)

    # Non-numeric volume is ignored; muted None leaves prior muted value.
    client._player_info = {
        "state": "PLAYING",
        "volume": {"muted": None, "volume": "loud"},
    }
    await client.refresh(_device(), skip_api=False)
    assert client.is_volume_muted is False
    assert client.volume_level == pytest.approx(0.8)


def test_get_last_called_variants():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    runtime["last_called"] = {"serialNumber": SERIAL}
    assert client._get_last_called() is True
    runtime["last_called"] = {"serialNumber": "APP"}
    client._app_device_list = [{"serialNumber": "APP"}]
    assert client._get_last_called() is True
    runtime["last_called"] = {"serialNumber": "OTHER"}
    assert client._get_last_called() is False
    runtime["last_called"] = None
    assert client._get_last_called() is False
    client.hass = None
    assert client._get_last_called() is False


@pytest.mark.asyncio
async def test_refresh_updates_device_fields_with_optional_defaults():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    device = _device(
        deviceTypeFriendlyName="Echo Show",
        locale="pt-BR",
        timeZoneId="America/Sao_Paulo",
        dnd=True,
    )
    with patch.object(client, "schedule_update_ha_state"):
        await client.refresh(device, skip_api=True)
    assert client._device_type_friendly_name == "Echo Show"
    assert client._locale == "pt-BR"
    assert client._timezone == "America/Sao_Paulo"
    assert client._dnd is True

    for key in ("deviceTypeFriendlyName", "locale", "timeZoneId", "dnd"):
        device.pop(key, None)
    with patch.object(client, "schedule_update_ha_state"):
        await client.refresh(device, skip_api=True)
    assert client._device_type_friendly_name is None
    assert client._locale == "en-US"
    assert client._timezone == "UTC"
    assert client._dnd is None
    assert client._assumed_state is False


def test_properties_and_volume_mute_branches():
    client = _client(available=False)
    assert client.available is False
    assert client.state == STATE_UNAVAILABLE
    client.available = True
    assert client.available is True
    assert client.assumed_state is False
    assert client.hidden is False
    client._capabilities = []
    assert client.hidden is True
    assert client.unique_id == SERIAL
    client._second_account_index = 1
    assert "@" not in client.unique_id
    assert "serial" in client.unique_id
    assert "test_example_com" in client.unique_id
    assert client.device_name == "Living room"
    assert client.device_serial_number == SERIAL
    assert client.cluster_members == []
    assert client.session is None
    assert client.update() is None
    assert client.should_poll is True
    assert client.source is None
    assert client.source_list == []
    assert client.dnd_state is None
    client.dnd_state = True
    assert client.dnd_state is True
    client._media_title = "Song"
    assert client.media_title == "Song"
    assert client.device_family == "ECHO"


def test_state_and_media_property_variants():
    client = _client()
    client._media_player_state = "PLAYING"
    assert client.state == MediaPlayerState.PLAYING
    assert client.media_content_type == MediaType.MUSIC
    client._media_player_state = "PAUSED"
    assert client.state == MediaPlayerState.PAUSED
    assert client.media_content_type == MediaType.MUSIC
    client._media_player_state = "IDLE"
    assert client.state == MediaPlayerState.IDLE
    assert client.media_content_type == MediaPlayerState.IDLE
    client._media_player_state = "UNKNOWN"
    assert client.state == MediaPlayerState.IDLE

    # Connected Bluetooth source takes precedence over media state.
    client._bluetooth_state = {
        "streamingState": "MUSIC",
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "connected": True,
                "profiles": ["A2DP-SOURCE"],
            }
        ],
    }
    assert client.state == MediaPlayerState.PLAYING
    client._bluetooth_state["streamingState"] = "NONE"
    assert client.state == MediaPlayerState.PAUSED
    client._bluetooth_state["streamingState"] = "PAUSED"
    assert client.state == MediaPlayerState.PAUSED
    client._bluetooth_state["streamingState"] = "OTHER"
    client._media_player_state = "PLAYING"
    assert client.state == MediaPlayerState.PLAYING

    client._source = "Phone"
    client._connected_bluetooth = "Phone"
    client._media_artist = "Streaming"
    assert client.media_artist == "Streaming from Phone"
    client._media_artist = None
    assert client.media_artist == "Streaming from Phone"
    client._media_artist = "Real Artist"
    assert client.media_artist == "Real Artist"
    client._media_album_name = "Album"
    assert client.media_album_name is None
    client._source = None
    assert client.media_album_name == "Album"
    client._media_duration = 100
    client._media_pos = 12
    assert client.media_duration is None
    assert client.media_position is None
    # Without a connected Bluetooth source the real values are returned.
    client._bluetooth_state = {}
    assert client.media_duration == 100
    assert client.media_position == 12

    client._session = {"mediaId": "BluetoothMediaId"}
    assert client.media_position_updated_at is None
    assert client.media_image_url is None
    assert client.icon == "mdi:music-note-bluetooth"
    client._connected_bluetooth = None
    client._attr_icon = "mdi:speaker"
    assert client.icon == "mdi:speaker"

    client._session = {"mediaId": "queue:1"}
    client._player_info = {"last_update": "PLAYED_AT"}
    assert client.media_position_updated_at == "PLAYED_AT"
    client._player_info = {}
    assert client.media_position_updated_at == client._last_update
    client._media_image_url = "http://img/(1).jpg"
    assert client.media_image_url == "http://img/%281%29.jpg"
    assert client.media_image_remotely_accessible is True
    client._media_image_url = None
    assert client.media_image_url is None
    assert client.media_image_remotely_accessible is False


def test_source_helpers_and_has_connected_bluetooth_source():
    client = _client()
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "connected": True,
                "profiles": ["A2DP-SOURCE", "HFP"],
            },
            {"friendlyName": "Tablet", "connected": False, "profiles": []},
        ]
    }
    client._source_list = client._get_source_list()
    assert client._source_list == [LOCAL_SPEAKER, "Phone"]
    assert client._get_source() == "Phone"
    assert client._get_connected_bluetooth() == "Phone"
    assert client._get_bluetooth_list() == ["Phone", "Tablet"]
    assert client._has_connected_bluetooth_source is True

    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "connected": True, "profiles": []}
        ]
    }
    client._source_list = [LOCAL_SPEAKER]
    assert client._get_source() == LOCAL_SPEAKER
    assert client._get_connected_bluetooth() == "Phone"
    assert client._has_connected_bluetooth_source is False
    client._bluetooth_state = {}
    assert client._get_source_list() == [LOCAL_SPEAKER]
    assert client._get_connected_bluetooth() is None
    assert client._get_bluetooth_list() == []
    assert client._has_connected_bluetooth_source is False


@pytest.mark.asyncio
async def test_async_select_source_local_and_bluetooth_paths():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "connected": False}
        ]
    }
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source(LOCAL_SPEAKER)
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.disconnect_bluetooth.assert_awaited_once()
    assert client.source == LOCAL_SPEAKER
    client.async_update.assert_not_awaited()

    client.alexa_api.set_bluetooth.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_select_source("Phone")
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_bluetooth.assert_awaited_once_with("AA:BB")
    assert client.source == "Phone"
    client.async_update.assert_awaited_once()

    # Unknown source still triggers the non-http2 refresh.
    client.alexa_api.set_bluetooth.reset_mock()
    client.async_update.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_select_source("Missing")
    client.alexa_api.set_bluetooth.assert_not_called()
    client.async_update.assert_awaited_once()

    # Without hass the API calls are awaited directly.
    client.hass = None
    client.async_update = AsyncMock()
    client.alexa_api.disconnect_bluetooth.reset_mock()
    client.alexa_api.set_bluetooth.reset_mock()
    with (
        patch.object(mp, "get_account", return_value={"options": {}}),
        patch.object(mp, "is_http2_enabled", return_value=True),
    ):
        await client.async_select_source(LOCAL_SPEAKER)
    client.alexa_api.disconnect_bluetooth.assert_awaited_once()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone")
    client.alexa_api.set_bluetooth.assert_awaited_once_with("AA:BB")


def _update_hass_and_client():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    # Reveal the real async_update method instead of the helper's AsyncMock.
    client.__dict__.pop("async_update", None)
    runtime["login_obj"] = client._login
    runtime["devices"]["media_player"][SERIAL] = _device()
    return hass, runtime, client


@pytest.mark.asyncio
async def test_async_update_guard_paths():
    hass, runtime, client = _update_hass_and_client()

    class _EnabledErrorClient(AlexaClient):
        @property
        def enabled(self):
            raise AttributeError("no enabled")

    err_client = _client(cls=_EnabledErrorClient, hass=hass)
    err_client.__dict__.pop("async_update", None)
    err_client.refresh = AsyncMock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await err_client.async_update()
    err_client.refresh.assert_awaited_once()

    client.refresh = AsyncMock()
    client.registry_entry = SimpleNamespace(disabled=True)
    await client.async_update()
    client.refresh.assert_not_awaited()

    client.registry_entry = None
    client.entity_id = None
    await client.async_update()
    assert client.assumed_state is True
    assert client.available is False

    client.entity_id = "media_player.living_room"
    client._assumed_state = False
    client._available = True
    client._login.session.closed = True
    await client.async_update()
    assert client.assumed_state is True
    assert client.available is False

    client._login.session.closed = False
    client._assumed_state = False
    client._available = True
    runtime["devices"]["media_player"].pop(SERIAL)
    await client.async_update()
    assert client.available is False
    client.refresh.assert_not_awaited()

    # No account data falls into the unavailable guard.
    client._available = True
    client._device_serial_number = SERIAL
    hass.config_entries.async_entries.return_value = []
    await client.async_update()
    assert client.assumed_state is True
    assert client.available is False


@pytest.mark.asyncio
async def test_async_update_schedules_play_refresh_and_last_poll():
    hass, runtime, client = _update_hass_and_client()
    client.refresh = AsyncMock(
        side_effect=lambda *a, **k: setattr(client, "_media_player_state", "PLAYING")
    )
    client._last_update = 0
    with (
        patch.object(mp, "is_http2_enabled", return_value=False),
        patch.object(mp, "async_call_later", MagicMock()) as call_later,
    ):
        await client.async_update()

    assert client._should_poll is False
    client.refresh.assert_awaited_once()
    assert client.refresh.await_args.args == (
        runtime["devices"]["media_player"][SERIAL],
    )
    call_later.assert_called_once()
    assert call_later.call_args.args[1] == 20
    client.schedule_update_ha_state.assert_called()

    # Recent last update while playing does not schedule again.
    client._last_update = mp.util.utcnow()
    with (
        patch.object(mp, "is_http2_enabled", return_value=False),
        patch.object(mp, "async_call_later", MagicMock()) as call_later,
    ):
        await client.async_update()
    call_later.assert_not_called()

    # Not playing with polling still enabled schedules the final 300s poll.
    client._media_player_state = "IDLE"
    client.refresh = AsyncMock()
    client._should_poll = True
    with (
        patch.object(mp, "is_http2_enabled", return_value=False),
        patch.object(mp, "async_call_later", MagicMock()) as call_later,
    ):
        await client.async_update()
    assert client._should_poll is False
    assert call_later.call_args.args[1] == 300

    # Not playing with polling already disabled schedules nothing.
    client._should_poll = False
    with (
        patch.object(mp, "is_http2_enabled", return_value=False),
        patch.object(mp, "async_call_later", MagicMock()) as call_later,
    ):
        await client.async_update()
    call_later.assert_not_called()


@pytest.mark.asyncio
async def test_async_update_push_enabled_disables_polling():
    hass, runtime, client = _update_hass_and_client()
    client.refresh = AsyncMock()
    client._should_poll = True
    with (
        patch.object(mp, "is_http2_enabled", return_value=True),
        patch.object(mp, "async_call_later", MagicMock()) as call_later,
    ):
        await client.async_update()
    assert client._should_poll is False
    call_later.assert_not_called()
    client.schedule_update_ha_state.assert_called()


@pytest.mark.asyncio
async def test_set_shuffle_and_repeat_with_and_without_hass():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    await client.async_set_shuffle(True)
    assert client.alexa_api._post_request.await_args.kwargs["data"] == {
        "type": "ShuffleCommand",
        "shuffle": True,
    }
    assert client.shuffle is True
    assert client._native_shuffle is True
    client.shuffle = False
    assert client.shuffle is False
    client.schedule_update_ha_state.assert_called()

    await client.async_set_repeat(RepeatMode.ALL)
    assert client.alexa_api._post_request.await_args.kwargs["data"] == {
        "type": "RepeatCommand",
        "repeat": True,
    }
    assert client.repeat_state is True
    assert client.repeat == RepeatMode.ALL
    client.alexa_api._post_request.reset_mock()
    await client.async_set_repeat(RepeatMode.OFF)
    assert client.alexa_api._post_request.await_args.kwargs["data"] == {
        "type": "RepeatCommand",
        "repeat": False,
    }
    assert client.repeat_state is False
    assert client.repeat == RepeatMode.OFF
    client.repeat_state = True
    assert client.repeat == RepeatMode.ALL

    client.hass = None
    client.alexa_api._post_request.reset_mock()
    await client.async_set_shuffle(False)
    assert client.alexa_api._post_request.await_args.kwargs["data"] == {
        "type": "ShuffleCommand",
        "shuffle": False,
    }
    await client.async_set_repeat(RepeatMode.ALL)
    assert client.alexa_api._post_request.await_args.kwargs["data"] == {
        "type": "RepeatCommand",
        "repeat": True,
    }


@pytest.mark.asyncio
async def test_standalone_mode_rejection_keeps_state_and_members_unchanged():
    """Rejected or failed commands do not mutate root, members or switches."""
    hass, runtime = _hass_with_account()
    root = _client(serial="GROUP", hass=hass)
    member = _client(serial="MEMBER", hass=hass)
    runtime["login_obj"] = root._login
    runtime["entities"]["media_player"] = {"GROUP": root, "MEMBER": member}
    member._playing_parent = root
    member.schedule_update_ha_state = MagicMock()
    root._shuffle = False
    root._native_shuffle = False
    root._repeat = False
    root._native_repeat = False
    root._native_attr_repeat = RepeatMode.OFF
    member._shuffle = False
    member._repeat = False
    member._attr_repeat = RepeatMode.OFF
    root.alexa_api._post_request = AsyncMock(return_value=None)

    with patch.object(mp, "async_dispatcher_send") as dispatch:
        await root.async_set_shuffle(True)
        await root.async_set_repeat(RepeatMode.ALL)

    assert root.shuffle is False
    assert root.repeat_state is False
    assert root._native_shuffle is False
    assert root._native_repeat is False
    assert member.shuffle is False
    assert member.repeat_state is False
    member.schedule_update_ha_state.assert_not_called()
    dispatch.assert_not_called()

    root.alexa_api._post_request = AsyncMock(side_effect=RuntimeError("network"))
    with pytest.raises(RuntimeError):
        await root.async_set_shuffle(True)
    with pytest.raises(RuntimeError):
        await root.async_set_repeat(RepeatMode.ALL)
    assert root.shuffle is False
    assert root.repeat_state is False
    member.schedule_update_ha_state.assert_not_called()

    root.alexa_api._post_request = AsyncMock(return_value=object())
    with patch.object(mp, "async_dispatcher_send") as dispatch:
        await root.async_set_shuffle(True)
        await root.async_set_repeat(RepeatMode.ALL)
    assert root.shuffle is True
    assert root._native_shuffle is True
    assert root.repeat_state is True
    assert root._native_repeat is True
    assert root._native_attr_repeat == RepeatMode.ALL
    assert root.repeat == RepeatMode.ALL
    assert member.shuffle is True
    assert member.repeat_state is True
    assert member.schedule_update_ha_state.call_count == 2
    assert dispatch.call_count == 2
    assert root.schedule_update_ha_state.call_count == 2


@pytest.mark.asyncio
async def test_standalone_owner_command_updates_group_members():
    """An unparented owner command updates current members optimistically."""
    hass, runtime = _hass_with_account()
    root = _client(serial="GROUP", hass=hass)
    member = _client(serial="MEMBER", hass=hass)
    runtime["login_obj"] = root._login
    runtime["entities"]["media_player"] = {
        "GROUP": root,
        "MEMBER": member,
    }
    member._playing_parent = root
    member.schedule_update_ha_state = MagicMock()
    member._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    with patch.object(mp, "async_dispatcher_send"):
        await root.async_set_shuffle(True)
        await root.async_set_repeat(RepeatMode.ALL)

    assert root.shuffle is True
    assert root._native_shuffle is True
    assert member.shuffle is True
    assert member._native_shuffle is None
    assert member.repeat_state is True
    assert member._native_repeat is None
    assert member.repeat == RepeatMode.ALL
    assert member.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert member.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert member._group_shuffle_repeat_features == (
        root._effective_shuffle_repeat_features()
    )
    member.schedule_update_ha_state.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "argument", "api_method"),
    [
        ("async_set_shuffle", True, "shuffle"),
        ("async_set_repeat", RepeatMode.ALL, "repeat"),
    ],
)
async def test_nested_group_refresh_orders_parents_before_children(
    method, argument, api_method
):
    """Recovery refreshes each parent before any member inheriting its view."""
    hass, runtime = _hass_with_account()
    root = _client(serial="ROOT", hass=hass)
    pair = _client(serial="PAIR", hass=hass)
    child = _client(serial="CHILD", hass=hass)
    other = _client(serial="OTHER", hass=hass)
    runtime["login_obj"] = child._login
    runtime["entities"]["media_player"] = {
        "OTHER": other,
        "PAIR": pair,
        "CHILD": child,
        "ROOT": root,
    }
    pair._playing_parent = root
    child._playing_parent = pair
    other._playing_parent = root
    calls = []
    for name, node in (
        ("root", root),
        ("pair", pair),
        ("child", child),
        ("other", other),
    ):
        node.alexa_api._post_request = AsyncMock(return_value=None)
        node.async_update = AsyncMock(side_effect=lambda name=name: calls.append(name))

    await getattr(child, method)(argument)

    assert calls == ["root", "pair", "other", "child"]


@pytest.mark.asyncio
async def test_nested_group_switch_refresh_orders_parents_before_children():
    """A rejected grouped switch command refreshes parents before children."""
    from custom_components.alexa_media.switch import RepeatSwitch

    hass, runtime = _hass_with_account()
    root = _client(serial="ROOT", hass=hass)
    pair = _client(serial="PAIR", hass=hass)
    child = _client(serial="CHILD", hass=hass)
    runtime["login_obj"] = child._login
    runtime["entities"]["media_player"] = {
        "ROOT": root,
        "PAIR": pair,
        "CHILD": child,
    }
    pair._playing_parent = root
    child._playing_parent = pair
    calls = []
    for name, node in (("root", root), ("pair", pair), ("child", child)):
        node.alexa_api._post_request = AsyncMock(return_value=None)
        node.async_update = AsyncMock(side_effect=lambda name=name: calls.append(name))
    switch = RepeatSwitch(child)
    switch._attr_name = "repeat"
    switch.alexa_api = MagicMock()
    switch.alexa_api._device = SimpleNamespace(
        device_serial_number="CHILD", _device_type="TEST"
    )
    switch.alexa_api._post_request = AsyncMock(return_value=None)
    switch.schedule_update_ha_state = MagicMock()

    await switch.async_turn_on()

    assert calls == ["root", "pair", "child"]


@pytest.mark.asyncio
async def test_standalone_switch_updates_current_group_members():
    """A root RepeatSwitch command updates members mirroring its view."""
    hass, runtime = _hass_with_account()
    root = _client(serial="GROUP", hass=hass)
    member = _client(serial="MEMBER", hass=hass)
    runtime["login_obj"] = root._login
    runtime["entities"]["media_player"] = {
        "GROUP": root,
        "MEMBER": member,
    }
    member._playing_parent = root
    member.schedule_update_ha_state = MagicMock()
    switch = RepeatSwitch(root)
    switch._attr_name = "Repeat"
    switch.alexa_api = root.alexa_api
    switch.schedule_update_ha_state = MagicMock()

    with patch.object(mp, "async_dispatcher_send") as dispatch:
        await switch.async_turn_on()

    assert member.repeat_state is True
    assert member._native_repeat is None
    assert member.repeat == RepeatMode.ALL
    member.schedule_update_ha_state.assert_called_once()
    assert dispatch.call_args.args[2] == {
        "group_mode_change": {"function": "repeat", "serials": ["GROUP", "MEMBER"]}
    }


@pytest.mark.asyncio
async def test_volume_level_guard_and_http2_update_branches():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass, available=False)
    runtime["login_obj"] = client._login
    await client.async_set_volume_level(0.5)
    client.alexa_api.set_volume.assert_not_called()

    client._available = True
    client._media_vol_level = 0.2
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.5)
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_volume.assert_awaited_once_with(0.5)
    assert client._previous_volume == pytest.approx(0.2)
    assert client.volume_level == pytest.approx(0.5)
    client.async_update.assert_not_awaited()

    client.alexa_api.set_volume.reset_mock()
    client.async_update.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_set_volume_level(0.8)
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_volume.assert_awaited_once_with(0.8)
    assert client.volume_level == pytest.approx(0.8)
    client.async_update.assert_awaited_once()

    client.hass = None
    client.alexa_api.set_volume.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.3)
    client.alexa_api.set_volume.assert_awaited_once_with(0.3)


@pytest.mark.asyncio
async def test_mute_volume_guard_and_hass_paths():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass, available=False)
    runtime["login_obj"] = client._login
    await client.async_mute_volume(True)
    client.alexa_api.set_volume.assert_not_called()

    client._available = True
    client._media_vol_level = 0.45
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(True)
    await asyncio.gather(*tasks)
    tasks.clear()
    assert client.is_volume_muted is True
    assert client._saved_volume == pytest.approx(0.45)
    client.alexa_api.set_volume.assert_awaited_once_with(0)
    client.async_update.assert_not_awaited()

    client.alexa_api.set_volume.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_mute_volume(False)
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_volume.assert_awaited_once_with(0.45)
    assert client.is_volume_muted is False
    client.async_update.assert_awaited_once()

    # No saved volume uses the 0.5 fallback.
    client._saved_volume = None
    client.alexa_api.set_volume.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(False)
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_volume.assert_awaited_once_with(0.5)

    # Without hass the API call is awaited directly.
    client.hass = None
    client._saved_volume = 0.6
    client.alexa_api.set_volume.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(False)
    client.alexa_api.set_volume.assert_awaited_once_with(0.6)
    client._saved_volume = 0.3
    client.alexa_api.set_volume.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(True)
    client.alexa_api.set_volume.assert_awaited_once_with(0)


def test_get_session_parent_variants():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    assert client._get_session_parent() is None

    parent = _client(serial="PARENT", hass=hass)
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._playing_parent = parent

    # Bluetooth streaming blocks forwarding.
    client._connected_bluetooth = "Phone"
    client._bluetooth_state = {"streamingState": "MUSIC"}
    assert client._get_session_parent() is None
    client._connected_bluetooth = None
    client._session = {"mediaId": "BluetoothMediaId"}
    assert client._get_session_parent() is None
    client._session = None
    client._bluetooth_state = {}
    assert client._get_session_parent() is parent
    client._playing_parent = None

    # Session/player_info parentSerialNumber must be in parent_clusters.
    client._player_info = {"dopplerId": {"parentSerialNumber": "PARENT"}}
    client._parent_clusters = []
    assert client._get_session_parent() is None
    client._parent_clusters = ["PARENT"]
    parent._media_player_state = "PAUSED"
    assert client._get_session_parent() is parent
    parent._media_player_state = "IDLE"
    assert client._get_session_parent() is None
    runtime["entities"]["media_player"].pop("PARENT")
    assert client._get_session_parent() is None
    client._parent_clusters = ["PARENT"]
    client.hass = None
    assert client._get_session_parent() is None


@pytest.mark.asyncio
async def test_media_play_guards_parent_and_direct_paths():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_player_state = "IDLE"
    await client.async_media_play()
    client.alexa_api.play.assert_not_called()

    client._media_player_state = "PLAYING"
    client._session = {"mediaId": "queue:1"}
    parent = _client(serial="PARENT", hass=hass)
    parent.async_media_play = AsyncMock()
    client._playing_parent = parent
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_media_play()
    parent.async_media_play.assert_awaited_once()
    client.alexa_api.play.assert_not_called()
    client.async_update.assert_awaited_once()

    parent.async_media_play.reset_mock()
    client._playing_parent = None
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_play()
    client.alexa_api.play.assert_awaited_once()
    parent.async_media_play.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_pause_guards_parent_hass_and_direct_paths():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_player_state = "IDLE"
    await client.async_media_pause()
    client.alexa_api.pause.assert_not_called()

    client._media_player_state = "PAUSED"
    parent = _client(serial="PARENT", hass=hass)
    parent.async_media_pause = AsyncMock()
    client._playing_parent = parent
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_pause()
    parent.async_media_pause.assert_awaited_once()
    client.alexa_api.pause.assert_not_called()

    client._playing_parent = None
    client._session = None
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_media_pause()
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.pause.assert_awaited_once()
    client.async_update.assert_awaited_once()

    client.hass = None
    client.alexa_api.pause.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_pause()
    client.alexa_api.pause.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_stop_paths():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass, available=False)
    runtime["login_obj"] = client._login
    await client.async_media_stop()
    client.alexa_api.stop.assert_not_called()

    client._available = True
    client._customer_id = "CUSTOMER"
    parent = _client(serial="PARENT", hass=hass)
    parent.async_media_stop = AsyncMock()
    client._playing_parent = parent
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_stop()
    parent.async_media_stop.assert_awaited_once()
    client.alexa_api.stop.assert_not_called()

    client._playing_parent = None
    runtime["options"][CONF_QUEUE_DELAY] = 2.5
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_media_stop()
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.stop.assert_awaited_once_with(
        customer_id="CUSTOMER", queue_delay=2.5
    )
    client.async_update.assert_awaited_once()

    # No-hass path uses awaited stop (get_account must be stubbed since hass is None).
    client.hass = None
    client.alexa_api.stop.reset_mock()
    with (
        patch.object(
            mp, "get_account", return_value={"options": {CONF_QUEUE_DELAY: 1.0}}
        ),
        patch.object(mp, "is_http2_enabled", return_value=True),
    ):
        await client.async_media_stop()
    client.alexa_api.stop.assert_awaited_once_with(
        customer_id="CUSTOMER", queue_delay=1.0
    )


@pytest.mark.asyncio
async def test_turn_on_and_off_clear_media_details():
    client = _client()
    client._media_title = "Song"
    client._media_artist = "Artist"
    client.async_media_pause = AsyncMock()
    client._should_poll = False
    await client.async_turn_on()
    assert client.should_poll is True
    client.async_media_pause.assert_awaited_once()

    client.async_media_pause.reset_mock()
    await client.async_turn_off()
    assert client.should_poll is False
    client.async_media_pause.assert_awaited_once()
    assert client.media_title is None
    assert client.media_artist is None


@pytest.mark.asyncio
async def test_next_and_previous_track_paths():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._media_player_state = "IDLE"
    await client.async_media_next_track()
    await client.async_media_previous_track()
    client.alexa_api.next.assert_not_called()
    client.alexa_api.previous.assert_not_called()

    client._media_player_state = "PLAYING"
    parent = _client(serial="PARENT", hass=hass)
    parent.async_media_next_track = AsyncMock()
    parent.async_media_previous_track = AsyncMock()
    client._playing_parent = parent
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_next_track()
        await client.async_media_previous_track()
    parent.async_media_next_track.assert_awaited_once()
    parent.async_media_previous_track.assert_awaited_once()

    client._playing_parent = None
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_media_next_track()
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.next.assert_awaited_once()
    client.async_update.assert_awaited_once()

    client.async_update.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=False):
        await client.async_media_previous_track()
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.previous.assert_awaited_once()
    client.async_update.assert_awaited_once()

    client.hass = None
    client.alexa_api.next.reset_mock()
    client.alexa_api.previous.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_media_next_track()
        await client.async_media_previous_track()
    client.alexa_api.next.assert_awaited_once()
    client.alexa_api.previous.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("send_method", "api_method"),
    [
        ("async_send_tts", "send_tts"),
        ("async_send_announcement", "send_announcement"),
        ("async_send_mobilepush", "send_mobilepush"),
        ("async_send_dropin_notification", "send_dropin_notification"),
    ],
)
async def test_send_notification_methods_with_and_without_hass(send_method, api_method):
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._customer_id = "CUSTOMER"
    api = getattr(client.alexa_api, api_method)
    await getattr(client, send_method)("message", title="T")
    await asyncio.gather(*tasks)
    tasks.clear()
    api.assert_awaited_once_with("message", customer_id="CUSTOMER", title="T")

    client.hass = None
    api.reset_mock()
    await getattr(client, send_method)("message", title="T")
    api.assert_awaited_once_with("message", customer_id="CUSTOMER", title="T")


def test_async_set_last_message_and_attributes():
    client = _client()
    client._last_called = True
    client._last_called_timestamp = 123
    client._last_called_summary = "sum"
    client._last_called_response = "resp"
    client._previous_volume = 0.5
    client._connected_bluetooth = "Phone"
    client._bluetooth_list = ["Phone"]
    client._history_records = [{"x": 1}]
    client.async_write_ha_state = MagicMock()

    client.async_set_last_message("", "tts")
    assert client._last_message is None
    assert client.async_write_ha_state.call_count == 0

    client.async_set_last_message("Hello", "tts", title="T", method="speak")
    assert client._last_message["message"] == "Hello"
    assert client._last_message["type"] == "tts"
    assert client._last_message["title"] == "T"
    assert client._last_message["method"] == "speak"
    assert client._last_message["timestamp"] is not None
    assert client.async_write_ha_state.call_count == 0  # no hass

    client.hass = MagicMock()
    client.async_set_last_message("Again", "announce")
    client.async_write_ha_state.assert_called_once()

    attrs = client.extra_state_attributes
    assert attrs["locale"] == "en-US"
    assert attrs["available"] is True
    assert attrs["last_called"] is True
    assert attrs["last_called_timestamp"] == 123
    assert attrs["last_called_summary"] == "sum"
    assert attrs["last_called_response"] == "resp"
    assert attrs["connected_bluetooth"] == "Phone"
    assert attrs["bluetooth_list"] == ["Phone"]
    assert attrs["history_records"] == [{"x": 1}]
    assert attrs["previous_volume"] == 0.5
    assert attrs["last_message"] == "Again"
    assert attrs["last_message_type"] == "announce"
    assert attrs["last_message_timestamp"] is not None
    assert ATTR_GROUP_MEMBERS not in attrs


@pytest.mark.asyncio
async def test_repeat_last_message_errors_and_tts_paths():
    hass, runtime = _hass_with_account(consume_tasks=False)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._customer_id = "CUSTOMER"

    with pytest.raises(ServiceValidationError, match="No message"):
        await client.async_repeat_last_message()

    client._last_message = {
        "message": "Hi",
        "type": "tts",
        "title": None,
        "method": None,
    }
    client._available = False
    with pytest.raises(ServiceValidationError, match="is unavailable"):
        await client.async_repeat_last_message()

    client._available = True
    runtime["options"].pop(CONF_QUEUE_DELAY, None)
    await client.async_repeat_last_message()
    client.alexa_api.send_tts.assert_awaited_once_with(
        "Hi",
        customer_id="CUSTOMER",
        queue_delay=DEFAULT_QUEUE_DELAY,
    )

    client.alexa_api.send_tts.reset_mock()
    runtime["options"][CONF_QUEUE_DELAY] = 3.0
    client._last_message = {
        "message": "Hello all",
        "type": "announce",
        "title": "Title",
        "method": "speak",
    }
    await client.async_repeat_last_message()
    client.alexa_api.send_announcement.assert_awaited_once_with(
        "Hello all",
        customer_id="CUSTOMER",
        targets=[SERIAL],
        title="Title",
        method="speak",
        queue_delay=3.0,
    )

    # Missing account fails with a service validation error.
    hass.config_entries.async_entries.return_value = []
    with pytest.raises(ServiceValidationError, match="No account found"):
        await client.async_repeat_last_message()


@pytest.mark.asyncio
async def test_repeat_last_message_login_error_paths():
    hass, runtime = _hass_with_account(consume_tasks=False)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._last_message = {
        "message": "Hi",
        "type": "tts",
        "title": None,
        "method": None,
    }
    client.alexa_api.send_tts = AsyncMock(side_effect=AlexapyLoginError)
    with patch.object(mp, "report_relogin_required") as report:
        with pytest.raises(AlexapyLoginError):
            await client.async_repeat_last_message()
    report.assert_called_once_with(hass, client._login, EMAIL)

    # Replaced login failure does not report relogin for the old login.
    report.reset_mock()
    new_login = _login()
    runtime["login_obj"] = new_login
    client.alexa_api.send_tts = AsyncMock(side_effect=AlexapyLoginError)
    with patch.object(mp, "report_relogin_required") as report:
        with pytest.raises(AlexapyLoginError):
            await client.async_repeat_last_message()
    report.assert_not_called()


@pytest.mark.asyncio
async def test_play_tts_cloud_say_announcement_and_ffmpeg_branches(tmp_path):
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    hass.config.path.side_effect = lambda part: str(tmp_path / part)
    client.async_send_tts = AsyncMock()

    with (
        patch.object(mp.media_source, "is_media_source_id", return_value=True),
        patch.object(
            mp.media_source,
            "async_resolve_media",
            AsyncMock(return_value=SimpleNamespace(url="http://src/abc.mp3")),
        ) as resolve,
        patch.object(
            mp, "async_process_play_media_url", return_value="http://processed/abc.mp3"
        ) as process,
        patch.object(mp.os.path, "exists", return_value=False),
        patch.object(mp, "_async_fetch_tts_audio", AsyncMock()) as fetch,
    ):
        await client.async_play_tts_cloud_say(
            "https://ha.example/",
            "media-source://tts/abc",
            **{ATTR_MEDIA_ANNOUNCE: True},
        )

    resolve.assert_awaited_once_with(hass, "media-source://tts/abc", client.entity_id)
    process.assert_called_once_with(hass, "http://src/abc.mp3")
    output_path = str(tmp_path / f"{UPLOAD_PATH}/abc_output.mp3")
    fetch.assert_awaited_once_with(hass, "http://processed/abc.mp3", output_path)
    client.async_send_tts.assert_awaited_once_with(
        "<audio src='https://ha.example/local/alexa_tts/abc_output.mp3' />"
    )

    # Cached output skips download/ffmpeg.
    client.async_send_tts.reset_mock()
    with (
        patch.object(mp.media_source, "is_media_source_id", return_value=True),
        patch.object(
            mp.media_source,
            "async_resolve_media",
            AsyncMock(return_value=SimpleNamespace(url="http://src/abc.mp3")),
        ),
        patch.object(
            mp, "async_process_play_media_url", return_value="http://processed/abc.mp3"
        ),
        patch.object(mp.os.path, "exists", return_value=True),
        patch.object(mp, "_async_fetch_tts_audio", AsyncMock()) as fetch,
    ):
        await client.async_play_tts_cloud_say(
            "https://ha.example/",
            "media-source://tts/abc",
            **{ATTR_MEDIA_ANNOUNCE: True},
        )
    fetch.assert_not_awaited()
    client.async_send_tts.assert_awaited_once_with(
        "<audio src='https://ha.example/local/alexa_tts/abc_output.mp3' />"
    )

    # Failed conversion must not dispatch playback.
    client.async_send_tts.reset_mock()
    failure = mp.subprocess.CalledProcessError(1, ["ffmpeg"])
    with (
        patch.object(mp.media_source, "is_media_source_id", return_value=False),
        patch.object(mp.os.path, "exists", return_value=False),
        patch.object(mp, "_async_fetch_tts_audio", AsyncMock(side_effect=failure)),
        pytest.raises(mp.subprocess.CalledProcessError),
    ):
        await client.async_play_tts_cloud_say(
            "https://ha.example/", "local.mp3", **{ATTR_MEDIA_ANNOUNCE: True}
        )
    client.async_send_tts.assert_not_awaited()

    # Non-announce path sends the streaming error message.
    client.async_send_tts.reset_mock()
    with (
        patch.object(mp.media_source, "is_media_source_id", return_value=False),
        patch.object(mp._LOGGER, "warning") as warning,
    ):
        await client.async_play_tts_cloud_say("https://ha.example/", "x.mp3")
    client.async_send_tts.assert_awaited_once_with(STREAMING_ERROR_MESSAGE)
    warning.assert_called_once_with(STREAMING_ERROR_MESSAGE)


@pytest.mark.parametrize(
    "other_url",
    [
        "http://src/audio/abc.mp3?voice=en",
        "https://other/audio/abc.mp3?voice=en",
        "https://src/other/abc.mp3?voice=en",
        "https://src/audio/abc.mp3?voice=fr",
        "https://src/audio/abc.mp3?voice=en&token=a%2Fb",
        "https://src/audio/../../abc.mp3?voice=en",
        "https://src/audio/abc.mp3?token=" + "x" * 4096,
    ],
    ids=[
        "scheme",
        "host",
        "path",
        "query",
        "encoded-query",
        "dot-segments",
        "long-url",
    ],
)
@pytest.mark.asyncio
async def test_play_tts_cloud_say_direct_url_cache(tmp_path, other_url):
    """Direct URLs use distinct, flat files and reuse the same URL's audio."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    hass.config.path.side_effect = lambda part: str(tmp_path / part)
    client.async_send_tts = AsyncMock()
    cache_dir = tmp_path / UPLOAD_PATH
    cache_dir.mkdir(parents=True)
    first_url = "https://src/audio/abc.mp3?voice=en"
    expected_files = {
        url: cache_dir / f"url_{hashlib.sha256(url.encode()).hexdigest()}_output.mp3"
        for url in (first_url, other_url)
    }

    async def fake_fetch(_hass, url, output_path):
        assert Path(output_path).parent == cache_dir
        Path(output_path).write_bytes(url.encode())

    with patch.object(
        mp, "_async_fetch_tts_audio", AsyncMock(side_effect=fake_fetch)
    ) as fetch:
        for url in (first_url, other_url, first_url):
            await client.async_play_tts_cloud_say(
                "https://ha.example/", url, **{ATTR_MEDIA_ANNOUNCE: True}
            )
            output = expected_files[url]
            assert output.read_bytes() == url.encode()
            client.async_send_tts.assert_awaited_with(
                f"<audio src='https://ha.example/local/alexa_tts/{output.name}' />"
            )

    assert [call.args[1] for call in fetch.await_args_list] == [first_url, other_url]
    assert client.async_send_tts.await_count == 3
    assert set(cache_dir.iterdir()) == set(expected_files.values())
    assert set(tmp_path.rglob("*.mp3")) == set(expected_files.values())


@asynccontextmanager
async def _tts_http(handler):
    """Use a real HTTP client/server and executor without contacting Alexa."""
    app = web.Application()
    app.router.add_get("/{name}", handler)
    loop = asyncio.get_running_loop()
    hass = SimpleNamespace(
        async_add_executor_job=lambda target, *args: loop.run_in_executor(
            None, target, *args
        )
    )
    async with TestServer(app) as server, ClientSession() as session:
        with patch.object(mp, "async_get_clientsession", return_value=session):
            yield hass, str(server.make_url("/"))


async def _tts_response(request):
    return web.Response(body=request.raw_path.encode())


def _fake_ffmpeg(command, *, check, timeout):
    assert check is True
    assert timeout == mp.TTS_CONVERSION_TIMEOUT
    assert command[0] == "ffmpeg"
    assert command[-1].endswith(".mp3")
    Path(command[-1]).write_bytes(Path(command[2]).read_bytes())


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_publishes_only_a_complete_file(tmp_path):
    output = tmp_path / "abc_output.mp3"

    def fake_ffmpeg(command, *, check, timeout):
        _fake_ffmpeg(command, check=check, timeout=timeout)
        assert not output.exists()

    async with _tts_http(_tts_response) as (hass, url):
        with patch.object(mp.subprocess, "run", side_effect=fake_ffmpeg):
            await mp._async_fetch_tts_audio(
                hass, url + "abc.mp3?sig=a%2Fb%2B", str(output)
            )

    assert output.read_bytes() == b"/abc.mp3?sig=a%2Fb%2B"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_is_not_disturbed_by_a_second_player(tmp_path):
    output = tmp_path / "abc_output.mp3"
    entered = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    inputs = []

    def fake_ffmpeg(command, *, check, timeout):
        inputs.append(command[2])
        if Path(command[2]).read_bytes() == b"/first.mp3":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
        _fake_ffmpeg(command, check=check, timeout=timeout)

    async with _tts_http(_tts_response) as (hass, url):
        with patch.object(mp.subprocess, "run", side_effect=fake_ffmpeg):
            first = asyncio.create_task(
                mp._async_fetch_tts_audio(hass, url + "first.mp3", str(output))
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                await mp._async_fetch_tts_audio(hass, url + "second.mp3", str(output))
                assert output.read_bytes() == b"/second.mp3"
            finally:
                release.set()
                await first

    assert len(set(inputs)) == 2
    assert output.read_bytes() == b"/first.mp3"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_leaves_no_file_when_ffmpeg_fails(tmp_path):
    def failing_ffmpeg(command, *, check, timeout):
        Path(command[-1]).write_bytes(b"half")
        raise mp.subprocess.CalledProcessError(1, command)

    async with _tts_http(_tts_response) as (hass, url):
        with (
            patch.object(mp.subprocess, "run", side_effect=failing_ffmpeg),
            pytest.raises(mp.subprocess.CalledProcessError),
        ):
            await mp._async_fetch_tts_audio(
                hass, url + "abc.mp3", str(tmp_path / "abc_output.mp3")
            )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("stage", ["headers", "body", "trickle"])
@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_download_deadline(tmp_path, monkeypatch, stage):
    release = asyncio.Event()
    output = tmp_path / "abc_output.mp3"

    async def stalled(request):
        if stage == "headers":
            await release.wait()
            return web.Response(body=b"late")
        response = web.StreamResponse()
        await response.prepare(request)
        try:
            await response.write(b"partial")
            if stage == "body":
                await release.wait()
            else:
                while not release.is_set():
                    await asyncio.sleep(0.02)
                    await response.write(b"x")
        except ConnectionResetError:
            pass
        return response

    monkeypatch.setattr(mp, "TTS_DOWNLOAD_TIMEOUT", 0.2)
    async with _tts_http(stalled) as (hass, url):
        try:
            with (
                patch.object(mp.subprocess, "run") as run,
                pytest.raises(HomeAssistantError, match="download timed out"),
            ):
                await asyncio.wait_for(
                    mp._async_fetch_tts_audio(hass, url + "abc.mp3", str(output)), 3
                )
            run.assert_not_called()
            assert not list(tmp_path.iterdir())
        finally:
            release.set()


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_http_error_and_retry(tmp_path):
    output = tmp_path / "abc_output.mp3"

    async def handler(request):
        if request.match_info["name"] == "fail":
            return web.Response(status=503)
        return web.Response(body=b"audio")

    async with _tts_http(handler) as (hass, url):
        with patch.object(mp.subprocess, "run", side_effect=_fake_ffmpeg) as run:
            with pytest.raises(HomeAssistantError, match="download failed") as error:
                await mp._async_fetch_tts_audio(
                    hass, url + "fail?authSig=secret", str(output)
                )
            assert "secret" not in str(error.value)
            run.assert_not_called()
            assert not list(tmp_path.iterdir())
            await mp._async_fetch_tts_audio(hass, url + "success", str(output))
    assert output.read_bytes() == b"audio"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_ffmpeg_timeout_reaps_process(tmp_path, monkeypatch):
    output = tmp_path / "abc_output.mp3"
    pid_file = tmp_path / "child.pid"
    real_run = mp.subprocess.run

    def stalled_ffmpeg(command, *, check, timeout):
        # Simulate another request publishing while this one is stalled.
        output.write_bytes(b"other request")
        real_run(
            [
                sys.executable,
                "-c",
                "import os, pathlib, sys, time; "
                "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
                "pathlib.Path(sys.argv[2]).write_bytes(b'partial'); time.sleep(60)",
                str(pid_file),
                command[-1],
            ],
            check=check,
            timeout=timeout,
        )

    monkeypatch.setattr(mp, "TTS_CONVERSION_TIMEOUT", 1)
    async with _tts_http(_tts_response) as (hass, url):
        with (
            patch.object(mp.subprocess, "run", side_effect=stalled_ffmpeg),
            pytest.raises(HomeAssistantError, match="conversion timed out"),
        ):
            await asyncio.wait_for(
                mp._async_fetch_tts_audio(hass, url + "abc.mp3", str(output)), 4
            )

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    pid_file.unlink()
    assert output.read_bytes() == b"other request"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.usefixtures("socket_enabled")
async def test_fetch_tts_audio_cancel_during_response(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stalled(request):
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b"partial")
        entered.set()
        await release.wait()
        return response

    output = tmp_path / "abc_output.mp3"
    async with _tts_http(stalled) as (hass, url):
        with patch.object(mp.subprocess, "run") as run:
            task = asyncio.create_task(
                mp._async_fetch_tts_audio(hass, url + "abc.mp3", str(output))
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
                run.assert_not_called()
                assert not list(tmp_path.iterdir())
            finally:
                release.set()


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.parametrize("write_fails", [False, True])
@pytest.mark.parametrize("stopped_by", ["deadline", "cancel"])
async def test_fetch_tts_audio_stops_during_stalled_write(
    tmp_path, monkeypatch, stopped_by, write_fails
):
    """The caller gets the result at once; cleanup waits for the stalled write."""
    entered = asyncio.Event()
    removed = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    original_append = mp._append_tts_audio
    original_remove = mp._remove_tts_work_files

    def blocked_write(path, chunk):
        if chunk:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        original_append(path, chunk)
        if chunk and write_fails:
            raise OSError("disk full")

    def remove(*paths):
        original_remove(*paths)
        loop.call_soon_threadsafe(removed.set)

    if stopped_by == "deadline":
        monkeypatch.setattr(mp, "TTS_DOWNLOAD_TIMEOUT", 0.5)
        expected = pytest.raises(HomeAssistantError, match="download timed out")
    else:
        expected = pytest.raises(asyncio.CancelledError)

    async with _tts_http(_tts_response) as (hass, url):
        with (
            patch.object(mp, "_append_tts_audio", side_effect=blocked_write),
            patch.object(mp, "_remove_tts_work_files", side_effect=remove),
            patch.object(mp.subprocess, "run") as run,
        ):
            task = asyncio.create_task(
                mp._async_fetch_tts_audio(
                    hass, url + "abc.mp3", str(tmp_path / "abc_output.mp3")
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                if stopped_by == "cancel":
                    task.cancel()
                with expected:
                    await asyncio.wait_for(asyncio.shield(task), 3)
                # The write is still blocked, so its file must not be removed yet.
                assert not release.is_set()
                assert not removed.is_set()
                assert list(tmp_path.iterdir())
            finally:
                release.set()
            await asyncio.wait_for(removed.wait(), 3)
            run.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.parametrize("conversion_fails", [False, True])
async def test_fetch_tts_audio_cancel_during_conversion(tmp_path, conversion_fails):
    entered = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    output = tmp_path / "abc_output.mp3"

    def blocked_ffmpeg(command, *, check, timeout):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        _fake_ffmpeg(command, check=check, timeout=timeout)
        if conversion_fails:
            raise mp.subprocess.CalledProcessError(1, command)

    async with _tts_http(_tts_response) as (hass, url):
        client_hass, runtime = _hass_with_account()
        client_hass.async_add_executor_job = hass.async_add_executor_job
        client_hass.config.path.return_value = str(output)
        client = _client(hass=client_hass)
        runtime["login_obj"] = client._login
        client.async_send_tts = AsyncMock()
        with (
            patch.object(mp.media_source, "is_media_source_id", return_value=False),
            patch.object(mp.subprocess, "run", side_effect=blocked_ffmpeg),
        ):
            task = asyncio.create_task(
                client.async_play_tts_cloud_say(
                    "https://ha.example/",
                    url + "abc.mp3",
                    **{ATTR_MEDIA_ANNOUNCE: True},
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
        client.async_send_tts.assert_not_awaited()

    if conversion_fails:
        assert not list(tmp_path.iterdir())
    else:
        assert output.read_bytes() == b"/abc.mp3"
        assert list(tmp_path.iterdir()) == [output]


def test_remove_tts_work_files_continues_after_cleanup_error(tmp_path, caplog):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    original = os.remove

    def remove(path):
        if path == str(first):
            raise PermissionError("cannot remove")
        original(path)

    with patch.object(mp.os, "remove", side_effect=remove):
        mp._remove_tts_work_files(str(first), str(second))
    assert first.exists()
    assert not second.exists()
    assert "Could not remove a temporary Alexa TTS audio file" in caplog.text


@pytest.mark.asyncio
async def test_play_media_music_branches():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client.async_play_tts_cloud_say = AsyncMock()
    client.async_send_tts = AsyncMock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_play_media("music", "m.mp3", extra={"x": 1})
    client.async_play_tts_cloud_say.assert_awaited_once_with(
        "https://ha.example", "m.mp3", extra={"x": 1}
    )

    runtime["options"][CONF_PUBLIC_URL] = ""
    client.async_play_tts_cloud_say.reset_mock()
    client.async_send_tts.reset_mock()
    with (
        patch.object(mp, "is_http2_enabled", return_value=True),
        patch.object(mp._LOGGER, "warning") as warning,
    ):
        await client.async_play_media("music", "m.mp3")
    client.async_play_tts_cloud_say.assert_not_awaited()
    client.async_send_tts.assert_awaited_once_with(PUBLIC_URL_ERROR_MESSAGE)
    warning.assert_called_once_with(PUBLIC_URL_ERROR_MESSAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "api_method", "with_kwargs"),
    [
        ("sequence", "send_sequence", True),
        ("routine", "run_routine", False),
        ("sound", "play_sound", True),
        ("skill", "run_skill", False),
        ("image", "set_background", False),
        ("custom", "run_custom", True),
        ("playlist", "play_music", True),
    ],
)
async def test_play_media_non_music_types_with_hass(
    media_type, api_method, with_kwargs
):
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._customer_id = "CUSTOMER"
    runtime["options"][CONF_QUEUE_DELAY] = 1.25
    api = getattr(client.alexa_api, api_method)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_play_media(media_type, "payload", foo="bar")
    await asyncio.gather(*tasks)

    if api_method == "play_music":
        expected_args = ("playlist", "payload")
        expected_kwargs = {
            "customer_id": "CUSTOMER",
            "queue_delay": 1.25,
            "timer": None,
        }
    elif api_method == "set_background":
        expected_args = ("payload",)
        expected_kwargs = {}
    elif api_method in ("run_routine", "run_skill"):
        expected_args = ("payload",)
        expected_kwargs = {"queue_delay": 1.25}
    else:
        expected_args = ("payload",)
        expected_kwargs = {"customer_id": "CUSTOMER", "queue_delay": 1.25}
    if with_kwargs:
        expected_kwargs["foo"] = "bar"
    api.assert_awaited_once_with(*expected_args, **expected_kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media_type,api_method",
    [
        ("sequence", "send_sequence"),
        ("routine", "run_routine"),
        ("sound", "play_sound"),
        ("skill", "run_skill"),
        ("image", "set_background"),
        ("custom", "run_custom"),
        ("playlist", "play_music"),
    ],
)
async def test_play_media_non_music_types_without_hass(media_type, api_method):
    client = _client()
    client.hass = None
    client._customer_id = "CUSTOMER"
    api = getattr(client.alexa_api, api_method)
    options = {"options": {CONF_QUEUE_DELAY: 2.0, CONF_PUBLIC_URL: "https://x"}}
    with (
        patch.object(mp, "get_account", return_value=options),
        patch.object(mp, "is_http2_enabled", return_value=False),
    ):
        await client.async_play_media(media_type, "payload")
    api.assert_awaited_once()
    if api_method != "set_background":
        assert api.await_args.kwargs["queue_delay"] == 2.0
    client.async_update.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"extra": {"timer": "15"}}, 15),
        ({"extra": {"timer": "not-a-number"}}, None),
        ({"extra": {"timer": 25}}, 25),
        ({"extra": {"timer": 1.5}}, None),
        ({}, None),
    ],
)
async def test_play_media_music_timer_parsing(extra, expected):
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    kwargs = {"foo": "bar", **extra}
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_play_media("playlist", "track", **kwargs)
    assert client.alexa_api.play_music.call_args.kwargs["timer"] == expected


def test_device_info_variants_and_should_poll():
    client = _client(second=1)
    client._device_type_friendly_name = "  Echo Show 8 (2nd Gen)  "
    info = client.device_info
    assert info["name"] == "Living room"
    assert info["manufacturer"] == "Amazon"
    assert info["model"] == "Echo Show 8"
    assert info["model_id"] == "A3S5BH2HU6VAYF"
    assert info["hw_version"] == "2nd Gen"
    assert info["serial_number"] == SERIAL
    assert info["sw_version"] == "1"
    assert info["identifiers"] == {("alexa_media", client.unique_id)}

    client._device_type_friendly_name = "Echo (21st Gen)"
    assert client.device_info["hw_version"] == "21st Gen"
    assert client.device_info["model"] == "Echo"

    client._device_type_friendly_name = None
    client._device_type = "UNKNOWN"
    client._device_family = "ECHO"
    assert client.device_info["model"] == "ECHO UNKNOWN"
    assert client.device_info["hw_version"] is None

    client._should_poll = False
    assert client.should_poll is False


@pytest.mark.asyncio
async def test_update_notify_targets_early_returns():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    hass.data = {DATA_ALEXAMEDIA: {}}
    with patch.object(mp, "async_call_later") as call_later:
        await client._update_notify_targets()
        call_later.assert_not_called()

        notify = object()  # lacks registered_targets
        hass.data = {DATA_ALEXAMEDIA: {"notify_service": notify}}
        await client._update_notify_targets()
        call_later.assert_not_called()
    hass.bus.fire.assert_not_called()


@pytest.mark.asyncio
async def test_update_notify_targets_registers_and_fires_event():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    runtime["last_called"] = {
        "serialNumber": SERIAL,
        "timestamp": 999,
        "summary": "s",
        "response": "r",
    }
    client._last_called_timestamp = 999
    client._last_called_summary = "s"
    client._last_called_response = "r"
    notify = MagicMock()
    notify.registered_targets = {}
    notify.targets = {}
    notify.last_called = False
    notify._target_service_name_prefix = "alexa_media"
    notify.async_register_services = AsyncMock()
    hass.data = {DATA_ALEXAMEDIA: {"notify_service": notify}}

    with patch.object(mp, "async_call_later", MagicMock()) as call_later:
        await client._update_notify_targets()

    notify.async_register_services.assert_awaited_once()
    call_later.assert_called_once()
    assert call_later.call_args.args[1] == 0
    callback = call_later.call_args.args[2]
    callback(None)
    hass.bus.fire.assert_called_once_with(
        "alexa_media_last_called_event",
        {
            "last_called": SERIAL,
            "name": "Living room",
            "timestamp": 999,
            "summary": "s",
            "response": "r",
        },
    )


@pytest.mark.asyncio
async def test_update_notify_targets_mismatch_toggle_and_error():
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    notify = MagicMock()
    notify.registered_targets = {}
    notify.targets = {"last_called": "some-uid"}
    notify.last_called = True
    notify._target_service_name_prefix = "alexa_media"
    registered_flags = []

    async def _register():
        registered_flags.append(notify.last_called)

    notify.async_register_services = AsyncMock(side_effect=_register)
    hass.data = {DATA_ALEXAMEDIA: {"notify_service": notify}}

    with patch.object(mp, "async_call_later", MagicMock()):
        await client._update_notify_targets()

    assert registered_flags == [True, False, True]
    assert notify.last_called is True

    registered_flags.clear()

    async def _register_failing():
        registered_flags.append(notify.last_called)
        if len(registered_flags) == 2:
            raise RuntimeError("boom")

    notify.async_register_services = AsyncMock(side_effect=_register_failing)
    notify.last_called = True
    with (
        patch.object(mp, "async_call_later", MagicMock()),
        patch.object(mp._LOGGER, "exception") as exception_log,
    ):
        await client._update_notify_targets()
    exception_log.assert_called_once()
    assert registered_flags == [True, False]
    assert notify.last_called is True


@pytest.mark.asyncio
async def test_update_notify_targets_duplicate_account_key_and_matching_mapping():
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    runtime = install_account(hass, EMAIL, {"entities": {"media_player": {}}})
    runtime2 = install_account(
        hass, EMAIL, {"entities": {"media_player": {}}}, url="amazon.co.uk"
    )
    client = _client(hass=hass)
    client._login = _login(url="amazon.co.uk")
    client.entity_id = "media_player.echo_1"
    runtime2["login_obj"] = client._login
    notify = MagicMock()
    notify.registered_targets = {
        "alexa_media_last_called_test_example_com_amazon_com": "com-client",
        "alexa_media_last_called_test_example_com_amazon_co_uk": client.unique_id,
    }
    notify.targets = {
        "last_called_test@example.com_amazon.com": "com-client",
        "last_called_test@example.com_amazon.co.uk": client.unique_id,
    }
    notify.last_called = True
    notify._target_service_name_prefix = "alexa_media"
    notify.async_register_services = AsyncMock()
    hass.data = {DATA_ALEXAMEDIA: {"notify_service": notify}}

    with patch.object(mp, "async_call_later", MagicMock()):
        await client._update_notify_targets()

    notify.async_register_services.assert_awaited_once()
    assert client._account_record() is runtime2
    assert runtime2 is not None


def _group_fixture():
    hass, runtime = _hass_with_account()
    login = _login()
    runtime["login_obj"] = login
    players = runtime["entities"]["media_player"]

    def add(serial, entity_id, parents=None, members=None, state="PLAYING"):
        player = _client(serial=serial, hass=hass)
        player.entity_id = entity_id
        player._parent_clusters = parents or []
        player._cluster_members = members or []
        player._media_player_state = state
        players[serial] = player
        return player

    pair = add(
        "PAIR",
        "media_player.pair",
        members=["SPEAKER", "SUB"],
        state="PLAYING",
    )
    speaker = add("SPEAKER", "media_player.speaker", parents=["PAIR"])
    sub = add("SUB", "media_player.sub", parents=["PAIR"])
    return hass, runtime, pair, speaker, sub


@pytest.mark.asyncio
async def test_group_members_nested_and_edge_paths():
    hass, runtime, pair, speaker, sub = _group_fixture()
    pair._media_player_state = "PLAYING"
    assert pair.group_members == [
        "media_player.pair",
        "media_player.speaker",
        "media_player.sub",
    ]
    assert ATTR_GROUP_MEMBERS in pair.extra_state_attributes

    # A pair that is idle leads no group.
    pair._media_player_state = "IDLE"
    assert pair.group_members is None
    pair._media_player_state = "PLAYING"

    # An ungrouped speaker with no parent session has no group.
    speaker._parent_clusters = []
    assert speaker.group_members is None
    speaker._parent_clusters = ["PAIR"]

    # Nested group: everywhere -> pair -> speakers; missing/duplicate skipped.
    everywhere = _client(serial="EVERYWHERE", hass=hass)
    everywhere.entity_id = "media_player.everywhere"
    everywhere._cluster_members = ["PAIR", "MISSING", "PAIR"]
    everywhere._media_player_state = "PLAYING"
    runtime["entities"]["media_player"]["EVERYWHERE"] = everywhere
    pair._parent_clusters = ["EVERYWHERE"]
    pair._playing_parent = everywhere
    speaker._playing_parent = pair
    sub._playing_parent = pair
    expected = [
        "media_player.everywhere",
        "media_player.pair",
        "media_player.speaker",
        "media_player.sub",
    ]
    assert everywhere.group_members == expected
    assert pair.group_members == expected
    assert speaker.group_members == expected

    # Disabled member is skipped.
    speaker.registry_entry = SimpleNamespace(disabled=True)
    assert pair.group_members == [
        "media_player.everywhere",
        "media_player.pair",
        "media_player.sub",
    ]
    speaker.registry_entry = None

    # A player whose entity_id has not been assigned is not listable and is
    # omitted from the group it follows.
    pair.entity_id = None
    assert pair._is_listable() is False
    assert pair.group_members == [
        "media_player.everywhere",
        "media_player.speaker",
        "media_player.sub",
    ]
    pair.entity_id = "media_player.pair"
    assert pair._is_listable() is True
    assert pair._is_active_group() is True

    # Unavailable/idle group or no hass returns no group members.
    everywhere._available = False
    assert pair.group_members is None
    everywhere._available = True
    pair.hass = None
    assert pair.group_members is None


@pytest.mark.asyncio
async def test_select_source_connects_one_of_two_devices_with_one_name():
    """Devices sharing a name must not all be sent a connect request."""
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": []},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "EE:FF", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone")
    await asyncio.gather(*tasks)

    client.alexa_api.set_bluetooth.assert_awaited_once_with("CC:DD")


@pytest.mark.asyncio
async def test_select_source_uses_distinct_labels_for_duplicate_bluetooth_names():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": []},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "EE:FF", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    client._source_list = client._get_source_list()

    assert client.source_list == [
        LOCAL_SPEAKER,
        "Phone (CC:DD)",
        "Phone (EE:FF)",
    ]
    assert client._get_bluetooth_list() == [
        "Phone",
        "Phone (CC:DD)",
        "Phone (EE:FF)",
    ]

    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (CC:DD)")
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_bluetooth.assert_awaited_once_with("CC:DD")
    assert client.source == "Phone (CC:DD)"

    client.alexa_api.set_bluetooth.reset_mock()
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (EE:FF)")
    await asyncio.gather(*tasks)
    tasks.clear()
    client.alexa_api.set_bluetooth.assert_awaited_once_with("EE:FF")
    assert client.source == "Phone (EE:FF)"

    client._bluetooth_state["pairedDeviceList"][2]["connected"] = True
    client._source_list = client._get_source_list()
    client._source = client._get_source()
    assert client.source == "Phone (EE:FF)"
    assert client._get_connected_bluetooth() == "Phone (EE:FF)"


def test_bluetooth_source_labels_are_unique_for_collisions_and_missing_addresses():
    client = _client()
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    assert client._get_source_list() == [
        LOCAL_SPEAKER,
        "Phone #1",
        "Phone #2",
    ]

    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
            {
                "friendlyName": "Phone (AA:BB)",
                "address": "EE:FF",
                "profiles": ["A2DP-SOURCE"],
            },
        ]
    }
    labels = client._get_source_list()[1:]
    assert len(set(labels)) == 3
    expected = [
        "Phone (AA:BB) [AA:BB]",
        "Phone (CC:DD)",
        "Phone (AA:BB) (EE:FF)",
    ]
    assert labels == expected
    paired = client._bluetooth_state["pairedDeviceList"]
    client._bluetooth_state["pairedDeviceList"] = list(reversed(paired))
    assert client._get_source_list()[1:] == list(reversed(expected))
    client._bluetooth_state["pairedDeviceList"] = paired


@pytest.mark.asyncio
async def test_bluetooth_source_labels_select_collisions_and_child_indexes():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    first, second = client._bluetooth_state["pairedDeviceList"]
    assert client._find_bluetooth_source("Phone #1")[1] is first
    assert client._find_bluetooth_source("Phone #2")[1] is second
    with patch.object(mp, "is_http2_enabled", return_value=True):
        with pytest.raises(HomeAssistantError, match="has no address"):
            await client.async_select_source("Phone #2")
    client.alexa_api.set_bluetooth.assert_not_awaited()

    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
            {
                "friendlyName": "Phone (AA:BB)",
                "address": "EE:FF",
                "profiles": ["A2DP-SOURCE"],
            },
        ]
    }
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (AA:BB) (EE:FF)")
    await asyncio.gather(*tasks)
    client.alexa_api.set_bluetooth.assert_awaited_once_with("EE:FF")
    assert client.source == "Phone (AA:BB) (EE:FF)"


def test_bluetooth_peer_named_local_speaker_gets_distinct_label():
    client = _client()
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": LOCAL_SPEAKER,
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            }
        ]
    }
    client._source_list = client._get_source_list()
    assert client.source_list == [LOCAL_SPEAKER, f"{LOCAL_SPEAKER} (AA:BB)"]
    assert client._get_source() == f"{LOCAL_SPEAKER} (AA:BB)"
    assert client._get_connected_bluetooth() == f"{LOCAL_SPEAKER} (AA:BB)"


@pytest.mark.asyncio
async def test_select_source_accepts_address_label_after_duplicate_removed():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    client._bluetooth_state["pairedDeviceList"].pop()
    client._source_list = client._get_source_list()
    assert client.source_list == [LOCAL_SPEAKER, "Phone"]

    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (AA:BB)")
    await asyncio.gather(*tasks)
    client.alexa_api.set_bluetooth.assert_awaited_once_with("AA:BB")
    assert client.source == "Phone"


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_saved_choice_that_fits_two_devices_is_rejected(reverse):
    """A name that is also another device's address label must not be guessed."""
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    devices = [
        {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
        {
            "friendlyName": "Phone (AA:BB)",
            "address": "EE:FF",
            "profiles": ["A2DP-SOURCE"],
        },
    ]
    client._bluetooth_state = {
        "pairedDeviceList": devices[::-1] if reverse else devices
    }
    client._source_list = client._get_source_list()
    assert sorted(client.source_list) == [
        LOCAL_SPEAKER,
        "Phone",
        "Phone (AA:BB) (EE:FF)",
    ]

    client._source = LOCAL_SPEAKER
    with (
        patch.object(mp, "is_http2_enabled", return_value=True),
        pytest.raises(ServiceValidationError, match="more than one device") as error,
    ):
        await client.async_select_source("Phone (AA:BB)")
    assert str(error.value).endswith("Choose one of: Phone, Phone (AA:BB) (EE:FF)")
    assert not tasks
    client.alexa_api.set_bluetooth.assert_not_called()
    assert client.source == LOCAL_SPEAKER

    for source, address in (("Phone", "AA:BB"), ("Phone (AA:BB) (EE:FF)", "EE:FF")):
        with patch.object(mp, "is_http2_enabled", return_value=True):
            await client.async_select_source(source)
        await asyncio.gather(*tasks)
        client.alexa_api.set_bluetooth.assert_awaited_once_with(address)
        client.alexa_api.set_bluetooth.reset_mock()
        tasks.clear()


@pytest.mark.parametrize(
    ("before", "after", "address"),
    [
        pytest.param(
            [(LOCAL_SPEAKER, "AA:BB")],
            [(LOCAL_SPEAKER, "AA:BB"), (f"{LOCAL_SPEAKER} 2", "CC:DD")],
            "AA:BB",
            id="numbered-lookalike-paired",
        ),
        pytest.param(
            [("Phone", "AA:BB"), ("Phone", "CC:DD")],
            [("Phone", "AA:BB"), ("Phone (AA:BB)", "EE:FF")],
            None,
            id="lookalike-replaces-duplicate",
        ),
        pytest.param(
            [(f"{LOCAL_SPEAKER} (AA:BB)", "CC:DD")],
            [
                (LOCAL_SPEAKER, "AA:BB"),
                (f"{LOCAL_SPEAKER} (AA:BB)", "CC:DD"),
                (f"{LOCAL_SPEAKER} (AA:BB)", "EE:FF"),
            ],
            None,
            id="two-lookalikes-of-a-label",
        ),
        pytest.param(
            [("Phone (AA:BB) (CC:DD)", "EE:FF")],
            [
                ("Phone", "AA:BB"),
                ("Phone (AA:BB)", "CC:DD"),
                ("Phone (AA:BB) (CC:DD)", "EE:FF"),
            ],
            None,
            id="lookalike-of-a-lookalike",
        ),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_saved_choice_never_moves_to_another_device(before, after, address, reverse):
    """The first device's saved choice connects it, or is rejected (None)."""
    client = _client()

    def pair(devices):
        devices = [
            {"friendlyName": name, "address": addr, "profiles": ["A2DP-SOURCE"]}
            for name, addr in devices
        ]
        client._bluetooth_state = {
            "pairedDeviceList": devices[::-1] if reverse else devices
        }
        return {
            device["address"]: label
            for label, device in client._bluetooth_source_entries()
        }

    saved = pair(before)[before[0][1]]
    labels = pair(after)
    assert len(set(labels.values())) == len(after)
    for addr, label in labels.items():
        assert client._find_bluetooth_source(label)[1]["address"] == addr
    if address is None:
        with pytest.raises(ServiceValidationError, match="more than one device"):
            client._find_bluetooth_source(saved)
    else:
        assert client._find_bluetooth_source(saved)[1]["address"] == address


@pytest.mark.parametrize("reverse", [False, True])
def test_speaker_named_like_a_source_label_is_not_mistaken_for_it(reverse):
    """A device that is never offered keeps a label that selects it."""
    client = _client()
    devices = [
        {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
        {
            "friendlyName": "Phone (AA:BB)",
            "address": "CC:DD",
            "profiles": ["A2DP-SINK"],
        },
    ]
    client._bluetooth_state = {
        "pairedDeviceList": devices[::-1] if reverse else devices
    }
    assert client._get_source_list() == [LOCAL_SPEAKER, "Phone"]
    assert sorted(client._get_bluetooth_list()) == ["Phone", "Phone (AA:BB) (CC:DD)"]
    selected = client._find_bluetooth_source("Phone (AA:BB) (CC:DD)")
    assert selected[1]["address"] == "CC:DD"
    with pytest.raises(ServiceValidationError, match="more than one device"):
        client._find_bluetooth_source("Phone (AA:BB)")


def test_source_label_never_takes_over_a_speaker_name():
    """A speaker's plain name must not become a source's label."""
    client = _client()
    speaker = f"{LOCAL_SPEAKER} (AA:BB) [AA:BB]"
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": LOCAL_SPEAKER,
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
            },
            {
                "friendlyName": f"{LOCAL_SPEAKER} (AA:BB)",
                "address": "CC:DD",
                "profiles": ["A2DP-SOURCE"],
            },
            {"friendlyName": speaker, "address": "EE:FF", "profiles": ["A2DP-SINK"]},
        ]
    }
    assert speaker not in client._get_source_list()
    with pytest.raises(ServiceValidationError, match="more than one device"):
        client._find_bluetooth_source(speaker)
    for label, device in client._bluetooth_source_entries():
        assert client._find_bluetooth_source(label)[1] is device


def test_device_listed_twice_keeps_distinct_labels():
    client = _client()
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    labels = [label for label, _device in client._bluetooth_source_entries()]
    assert labels == ["Phone", "Phone (AA:BB)"]
    for label in labels:
        assert client._find_bluetooth_source(label)[1]["address"] == "AA:BB"


def test_bluetooth_collision_labels_are_order_independent():
    client = _client()
    devices = [
        {
            "friendlyName": LOCAL_SPEAKER,
            "address": "AA:BB",
            "profiles": ["A2DP-SOURCE"],
        },
        {
            "friendlyName": f"{LOCAL_SPEAKER} 2",
            "address": "CC:DD",
            "profiles": ["A2DP-SOURCE"],
        },
    ]
    client._bluetooth_state = {"pairedDeviceList": devices}
    labels = {
        device["address"]: label for label, device in client._bluetooth_source_entries()
    }
    assert labels == {
        "AA:BB": f"{LOCAL_SPEAKER} (AA:BB)",
        "CC:DD": f"{LOCAL_SPEAKER} 2",
    }

    client._bluetooth_state = {"pairedDeviceList": list(reversed(devices))}
    reversed_labels = {
        device["address"]: label for label, device in client._bluetooth_source_entries()
    }
    assert reversed_labels == labels


@pytest.mark.asyncio
async def test_raw_name_preferred_over_retained_alias_and_stale_bracket_alias():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SINK"],
            },
            {
                "friendlyName": "Phone (AA:BB)",
                "address": "CC:DD",
                "profiles": ["A2DP-SOURCE"],
            },
            {
                "friendlyName": "Phone (AA:BB)",
                "address": "EE:FF",
                "profiles": ["A2DP-SOURCE"],
            },
        ]
    }
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (AA:BB)")
    await asyncio.gather(*tasks)
    client.alexa_api.set_bluetooth.assert_awaited_once_with("CC:DD")

    client.alexa_api.set_bluetooth.reset_mock()
    tasks.clear()
    client._bluetooth_state = {
        "pairedDeviceList": [
            {"friendlyName": "Phone", "address": "AA:BB", "profiles": ["A2DP-SOURCE"]},
            {"friendlyName": "Phone", "address": "CC:DD", "profiles": ["A2DP-SOURCE"]},
        ]
    }
    client._source_list = client._get_source_list()
    assert client._source_list == [LOCAL_SPEAKER, "Phone (AA:BB)", "Phone (CC:DD)"]
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_select_source("Phone (AA:BB) [AA:BB]")
    await asyncio.gather(*tasks)
    client.alexa_api.set_bluetooth.assert_awaited_once_with("AA:BB")


@pytest.mark.parametrize("sink_first", [False, True])
def test_bluetooth_sink_twin_keeps_source_label_and_never_becomes_source(sink_first):
    client = _client()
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
    devices = [sink, source] if sink_first else [source, sink]
    client._bluetooth_state = {"pairedDeviceList": devices}
    client._source_list = client._get_source_list()

    assert client.source_list == [LOCAL_SPEAKER, "Phone"]
    entries = {
        device["address"]: label for label, device in client._bluetooth_source_entries()
    }
    assert entries["AA:BB"] == "Phone"
    assert entries["CC:DD"] != "Phone"
    assert entries["CC:DD"] not in client.source_list
    assert client._get_bluetooth_list() == [
        entries[device["address"]] for device in devices
    ]
    assert client._get_source() == LOCAL_SPEAKER
    assert client._get_connected_bluetooth() == entries["CC:DD"]

    source["connected"] = True
    sink["connected"] = False
    assert client._get_source() == "Phone"
    assert client._get_connected_bluetooth() == "Phone"


def test_bluetooth_mixed_address_duplicate_labels_are_order_independent():
    client = _client()
    addressed = {
        "friendlyName": "Phone",
        "address": "AA:BB",
        "profiles": ["A2DP-SOURCE"],
    }
    addressless = {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]}
    expected = {"AA:BB": "Phone (AA:BB)", None: "Phone #1"}
    for devices in ([addressed, addressless], [addressless, addressed]):
        client._bluetooth_state = {"pairedDeviceList": devices}
        labels = {
            device.get("address"): label
            for label, device in client._bluetooth_source_entries()
        }
        assert labels == expected


def test_bluetooth_generated_number_collision_is_order_independent():
    client = _client()
    literal = {"friendlyName": "Phone #1", "profiles": ["A2DP-SOURCE"]}
    phone_a = {
        "friendlyName": "Phone",
        "profiles": ["A2DP-SOURCE", "A2DP-SINK"],
    }
    phone_b = {"friendlyName": "Phone", "profiles": ["A2DP-SOURCE"]}
    expected = {
        "literal": "Phone #1",
        "A2DP-SINK,A2DP-SOURCE": "Phone #2",
        "A2DP-SOURCE": "Phone #3",
    }

    def identifier(device):
        if device is literal:
            return "literal"
        return ",".join(sorted(device["profiles"]))

    for devices in ([phone_a, phone_b, literal], [literal, phone_b, phone_a]):
        client._bluetooth_state = {"pairedDeviceList": devices}
        labels = {
            identifier(device): label
            for label, device in client._bluetooth_source_entries()
        }
        assert labels == expected


@pytest.mark.asyncio
async def test_handle_event_idle_parent_clears_group_view_and_features():
    """An IDLE parent_state push restores native modes and feature bits."""
    hass, runtime = _hass_with_account()
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    parent = _client(serial="PARENT", hass=hass)
    parent._media_player_state = "PLAYING"
    runtime["entities"]["media_player"]["PARENT"] = parent
    client._native_shuffle = False
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    client._group_view_active = True
    client._group_shuffle_repeat_features = (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    client._shuffle = True
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.NEXT_TRACK
    )

    with patch.object(mp, "async_dispatcher_send", MagicMock()) as dispatch:
        await client._handle_event(
            {
                "parent_state": {
                    "dopplerId": {
                        "deviceSerialNumber": SERIAL,
                        "parentSerialNumber": "PARENT",
                    },
                    "state": "IDLE",
                    "volume": {"muted": False, "volume": 0.4},
                }
            }
        )

    assert client._playing_parent is None
    assert client._group_view_active is False
    assert client._group_shuffle_repeat_features is None
    assert client._shuffle is False
    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert not client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.NEXT_TRACK
    mode_events = [
        call.args[2]["group_mode_change"]
        for call in dispatch.call_args_list
        if "group_mode_change" in call.args[2]
    ]
    assert mode_events == [
        {"function": "shuffle", "serials": [SERIAL]},
        {"function": "repeat", "serials": [SERIAL]},
    ]
