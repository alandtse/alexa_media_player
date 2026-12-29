"""HTTP2 push, coordinator refresh and setup reuse tests for __init__.py."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, suppress
from datetime import timedelta
from json import JSONDecodeError, dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, AlexapyConnectionError, AlexapyLoginError
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.exceptions import ConfigEntryNotReady
from integration_test_helpers import (
    ECHO,
    EMAIL,
    _FakeHTTP2,
    _make_login,
    _StopSetup,
    capture_setup,
    intercept_last_called_setup,
)
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import (
    ALEXA_COMPONENTS,
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_DEVICES,
    CONF_OAUTH,
    DOMAIN,
)

SERIAL_B = "G090EDGE00000002"
SERIAL_NEW = "G090EDGE00000003"
CUSTOMER = "CUSTOMER"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


@pytest.fixture(autouse=True)
def _reset_http2_state():
    """Keep the fake HTTP2 class state from leaking between tests."""
    _FakeHTTP2.last = None
    _FakeHTTP2.run_error = None
    yield
    _FakeHTTP2.last = None
    _FakeHTTP2.run_error = None


def _message(command: str | None, payload, *, resource=None, timestamp=None):
    """Build one http2 push message carrying a single rendering update."""
    if resource is None:
        resource = {}
        if command is not None:
            resource["command"] = command
        if payload is not None:
            resource["payload"] = dumps(payload)
        if timestamp is not None:
            resource["timeStamp"] = timestamp
    return {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    {"resourceMetadata": dumps(resource)},
                ]
            }
        }
    }


def _device(serial: str, name: str, capabilities=("MUSIC_SKILL",)):
    return {
        "serialNumber": serial,
        "accountName": name,
        "capabilities": list(capabilities),
        "deviceFamily": "ECHO",
        "deviceType": "A3RMGO6LYLH7YN",
        "softwareVersion": "1",
        "online": True,
        "auth_info": None,
    }


def _dispatched(dispatch, key):
    """Return every payload dispatched under ``key`` so far."""
    return [
        call.args[2][key] for call in dispatch.call_args_list if key in call.args[2]
    ]


async def _finish_update(captured):
    """Drain the background notifications task started by a refresh."""
    task = captured.account.get("notifications_init_task")
    if task is not None:
        await task


def _api_patches(**overrides):
    """Patch every Amazon call made by the coordinator refresh."""
    values = {
        "get_devices": AsyncMock(return_value=[]),
        "get_bluetooth": AsyncMock(return_value={}),
        "get_device_preferences": AsyncMock(return_value={}),
        "get_dnd_state": AsyncMock(return_value={}),
        "get_notification_states": AsyncMock(return_value=[]),
        "get_ascending_alarm_states": AsyncMock(return_value=None),
        "get_authentication": AsyncMock(return_value=None),
        "get_network_details": AsyncMock(return_value={}),
        "get_notifications": AsyncMock(return_value=[]),
        "get_last_device_serial": AsyncMock(return_value=None),
        "get_customer_history_records": AsyncMock(return_value=[]),
    }
    values.update(overrides)
    return [
        patch.object(AlexaAPI, "get_entity_state_gql", None, create=True),
        patch.object(alexa_media, "get_entity_data", AsyncMock(return_value={})),
        patch.object(alexa_media, "async_dispatcher_send"),
        patch.object(alexa_media, "_async_update_last_called_global", AsyncMock()),
        *[patch.object(AlexaAPI, name, mock) for name, mock in values.items()],
    ]


async def _run_update(captured, hass, *, extra=None):
    """Call the captured coordinator update method with all mocks active."""
    patches = _api_patches()
    if extra:
        patches.extend(extra)
    trigger = captured.account.get("last_called_probe_trigger")
    if not isinstance(trigger, MagicMock):
        captured.account["last_called_probe_trigger"] = None
    created = []
    original_create = hass.async_create_background_task

    def _track(target, name, *args, **kwargs):
        task = original_create(target, name, *args, **kwargs)
        created.append(task)
        return task

    patches.append(
        patch.object(hass, "async_create_background_task", side_effect=_track)
    )
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        stack.enter_context(patch.object(alexa_media.asyncio, "sleep", AsyncMock()))
        try:
            return await captured.update_method()
        finally:
            await _finish_update(captured)
            for task in created:
                if task is not None and not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task


async def _push_setup(hass):
    """Capture an HTTP2 setup with one known media player for push tests."""
    captured = await capture_setup(hass, http2_client=_FakeHTTP2)
    account = captured.account
    account["entities"]["media_player"][ECHO] = MagicMock(entity_id="media_player.edge")
    account["devices"]["media_player"][ECHO] = _device(ECHO, "Edge")
    metadata = alexa_media.discovery_routing(account).device_metadata
    metadata.inventory(metadata.begin(), [_device(ECHO, "Edge")])
    trigger = MagicMock()
    account["last_called_probe_trigger"] = trigger
    return captured, account, trigger, account["http2"].msg_callback


@pytest.mark.asyncio
async def test_http2_push_media_volume_equalizer_activity(hass):
    captured, account, trigger, msg = await _push_setup(hass)

    with patch.object(alexa_media, "async_dispatcher_send") as dispatch:
        await msg({"directive": {"payload": {"renderingUpdates": []}}})
        await msg(
            {
                "directive": {
                    "payload": {
                        "renderingUpdates": [
                            {"resourceMetadata": "not-json"},
                            {
                                "resourceMetadata": dumps(
                                    {
                                        "command": "PUSH_AUDIO_PLAYER_STATE",
                                        "payload": 123,
                                    }
                                )
                            },
                            {
                                "resourceMetadata": dumps(
                                    {"command": None, "payload": None}
                                )
                            },
                        ]
                    }
                }
            }
        )
    dispatch.assert_not_called()

    with (
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(
                return_value={
                    "bluetoothStates": [
                        {
                            "deviceSerialNumber": ECHO,
                            "pairedDevice": {"name": "Speaker"},
                        }
                    ]
                }
            ),
        ),
        patch.object(
            AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        await msg(
            _message(
                "PUSH_AUDIO_PLAYER_STATE",
                {"dopplerId": {"deviceSerialNumber": ECHO}},
            )
        )
        assert _dispatched(dispatch, "player_state") == [
            {"dopplerId": {"deviceSerialNumber": ECHO}}
        ]

        key_payload = {
            "key": {"entryId": "a#b#" + ECHO},
            "volumeSetting": None,
        }
        await msg(_message("PUSH_AUDIO_PLAYER_STATE", key_payload))
        sent = _dispatched(dispatch, "player_state")[-1]
        assert sent["key"]["serialNumber"] == ECHO

        dispatch.reset_mock()
        await msg(_message("NotifyNowPlayingUpdated", {"foo": "bar"}))
        assert _dispatched(dispatch, "now_playing") == [{"foo": "bar"}]

        dispatch.reset_mock()
        await msg(
            _message(
                "PUSH_VOLUME_CHANGE",
                {
                    "dopplerId": {"deviceSerialNumber": ECHO},
                    "volumeSetting": 5,
                    "isMuted": False,
                    "destinationUserId": CUSTOMER,
                },
                timestamp=100,
            )
        )
        assert account["last_volumes"][ECHO]["volumeSetting"] == 5
        trigger.assert_not_called()
        assert _dispatched(dispatch, "player_state")[-1]["volumeSetting"] == 5

        eq_payload = {
            "dopplerId": {"deviceSerialNumber": ECHO},
            "bass": 1,
            "treble": 2,
            "midrange": 3,
            "destinationUserId": CUSTOMER,
        }
        await msg(_message("PUSH_EQUALIZER_STATE_CHANGE", eq_payload, timestamp=101))
        trigger.assert_called_once_with("PUSH_EQUALIZER_STATE_CHANGE", 101)
        assert _dispatched(dispatch, "player_state")[-1] == eq_payload

        dispatch.reset_mock()
        await msg(_message("PUSH_EQUALIZER_STATE_CHANGE", eq_payload, timestamp=102))
        assert trigger.call_count == 2
        assert _dispatched(dispatch, "player_state") == [eq_payload]

        await msg(
            _message(
                "PUSH_VOLUME_CHANGE",
                {
                    "dopplerId": {"deviceSerialNumber": ECHO},
                    "volumeSetting": 6,
                    "isMuted": False,
                    "destinationUserId": CUSTOMER,
                },
                timestamp=103,
            )
        )
        assert trigger.call_count == 3
        assert trigger.call_args.args == ("PUSH_VOLUME_CHANGE", 103)
        queued = account["last_called_activity_queue"]
        assert queued[-1]["serial"] == ECHO
        assert queued[-1]["activity_ts"] == 101
        assert queued[-1]["latest_activity_ts"] == 103
        assert len(account["http2_activity"]["serials"][ECHO]) >= 4
    await captured.close()


@pytest.mark.asyncio
async def test_http2_push_malformed_timestamps_connectivity_queue_and_bluetooth(hass):
    captured, account, _trigger, msg = await _push_setup(hass)
    eq_payload = {
        "dopplerId": {"deviceSerialNumber": ECHO},
        "bass": 1,
        "treble": 2,
        "midrange": 3,
        "destinationUserId": CUSTOMER,
    }

    with (
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(
                return_value={
                    "bluetoothStates": [
                        {
                            "deviceSerialNumber": ECHO,
                            "pairedDevice": {"name": "Speaker"},
                        }
                    ]
                }
            ),
        ) as get_bluetooth,
        patch.object(
            AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        dispatch.reset_mock()
        await msg(
            _message(
                "PUSH_VOLUME_CHANGE",
                {
                    "dopplerId": {"deviceSerialNumber": ECHO},
                    "volumeSetting": 7,
                    "isMuted": False,
                },
                timestamp="bad-ts",
            )
        )
        await msg(
            _message(
                "PUSH_EQUALIZER_STATE_CHANGE",
                eq_payload,
                timestamp="bad-ts",
            )
        )
        player_states = _dispatched(dispatch, "player_state")
        assert len(player_states) == 2
        assert player_states[0]["volumeSetting"] == 7
        assert player_states[1] == eq_payload

        connectivity = alexa_media.connectivity_state(account)
        connectivity.values[ECHO] = None
        dispatch.reset_mock()
        await msg(
            _message(
                "PUSH_DOPPLER_CONNECTION_CHANGE",
                {
                    "dopplerId": {"deviceSerialNumber": ECHO},
                    "dopplerConnectionState": "ONLINE",
                },
            )
        )
        assert connectivity.values[ECHO] is True
        assert _dispatched(dispatch, "player_state")[-1] == {
            "dopplerId": {"deviceSerialNumber": ECHO},
            "dopplerConnectionState": "ONLINE",
        }

        await msg(
            _message(
                "PUSH_MEDIA_QUEUE_CHANGE",
                {"dopplerId": {"deviceSerialNumber": ECHO}, "queue": []},
            )
        )
        assert _dispatched(dispatch, "queue_state")[-1]["queue"] == []

        dispatch.reset_mock()
        await msg(
            _message(
                "PUSH_BLUETOOTH_STATE_CHANGE",
                {
                    "dopplerId": {"deviceSerialNumber": ECHO},
                    "bluetoothEvent": "DEVICE_CONNECTED",
                    "bluetoothEventSuccess": True,
                },
            )
        )
        get_bluetooth.assert_awaited_once_with(captured.login)
        assert (
            _dispatched(dispatch, "bluetooth_change")[-1]["deviceSerialNumber"] == ECHO
        )
        assert account["devices"]["media_player"][ECHO]["bluetooth_state"]

        dispatch.reset_mock()
        with patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(
                return_value={
                    "bluetoothStates": [
                        {"deviceSerialNumber": SERIAL_B, "pairedDevice": {}}
                    ]
                }
            ),
        ) as get_bluetooth_disconnected:
            await msg(
                _message(
                    "PUSH_BLUETOOTH_STATE_CHANGE",
                    {
                        "dopplerId": {"deviceSerialNumber": ECHO},
                        "bluetoothEvent": "DEVICE_DISCONNECTED",
                        "bluetoothEventSuccess": True,
                    },
                )
            )
        get_bluetooth_disconnected.assert_awaited_once_with(captured.login)
        assert _dispatched(dispatch, "bluetooth_change") == []
    await captured.close()


@pytest.mark.asyncio
async def test_http2_push_unhandled_commands_and_list_updates(hass):
    captured, account, _trigger, msg = await _push_setup(hass)
    with (
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(return_value={"bluetoothStates": []}),
        ),
        patch.object(
            AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        account["http2_activity"]["serials"].clear()
        dispatch.reset_mock()
        for command in (
            "PUSH_DELETE_DOPPLER_ACTIVITIES",
            "PUSH_CONTENT_FOCUS_CHANGE",
            "PUSH_MEDIA_PREFERENCE_CHANGE",
            "MATTER_SETUP_NOTIFICATION",
            "UNKNOWN_COMMAND",
        ):
            await msg(
                _message(
                    command,
                    {"dopplerId": {"deviceSerialNumber": ECHO}},
                )
            )
        dispatch.assert_not_called()

        lists = MagicMock()
        lists.async_request_refresh = AsyncMock()
        account["alexa_lists"] = lists
        await msg(
            _message(
                "PUSH_TODO_CHANGE",
                {"dopplerId": {"deviceSerialNumber": ECHO}},
            )
        )
        lists.async_request_refresh.assert_awaited_once()
        account["alexa_lists"] = None
        await msg(
            _message(
                "PUSH_LIST_CHANGE",
                {"dopplerId": {"deviceSerialNumber": ECHO}},
            )
        )
    await captured.close()


@pytest.mark.asyncio
async def test_http2_push_notifications_and_dnd(hass):
    captured, account, _trigger, msg = await _push_setup(hass)
    with (
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(return_value={"bluetoothStates": []}),
        ),
        patch.object(
            AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        dispatch.reset_mock()
        with patch.object(
            AlexaAPI, "get_notifications", AsyncMock(return_value=[])
        ) as get_notifications:
            await msg(
                _message(
                    "PUSH_NOTIFICATION_CHANGE",
                    {"dopplerId": {"deviceSerialNumber": ECHO}},
                )
            )
            task = account["notifications_refresh_task"]
            assert task is not None
            await task
        get_notifications.assert_awaited_once_with(captured.login)
        notification_payloads = [
            call.args[2]["notification_update"]
            for call in dispatch.call_args_list
            if "notification_update" in call.args[2]
        ]
        assert notification_payloads == [{"dopplerId": {"deviceSerialNumber": ECHO}}]
        assert account["notifications_pending"] == set()

        account["http2_activity"]["serials"].clear()
        with (
            patch.object(
                AlexaAPI, "get_dnd_state", AsyncMock(return_value={})
            ) as get_dnd,
            patch.object(alexa_media.time, "time", return_value=1000.0),
        ):
            for index in range(4):
                await msg(
                    _message(
                        "PUSH_EQUALIZER_STATE_CHANGE",
                        {
                            "dopplerId": {"deviceSerialNumber": ECHO},
                            "bass": index,
                            "treble": 0,
                            "midrange": 0,
                        },
                    )
                )
        get_dnd.assert_awaited_once_with(captured.login)
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("still_logged_in", [False, True])
async def test_bluetooth_login_error_asks_for_a_login_only_when_needed(
    hass, still_logged_in
):
    """A Bluetooth read that loses the login reports it once, or restores it."""
    captured, account, _trigger, msg = await _push_setup(hass)
    login = captured.login
    del login._login  # Only entities have one; a mock would invent it.
    relogins = async_capture_events(hass, "alexa_media_relogin_required")
    connected = _message(
        "PUSH_BLUETOOTH_STATE_CHANGE",
        {
            "dopplerId": {"deviceSerialNumber": ECHO},
            "bluetoothEvent": "DEVICE_CONNECTED",
            "bluetoothEventSuccess": True,
        },
    )
    cached = {"deviceSerialNumber": ECHO, "pairedDeviceList": []}
    account["devices"]["media_player"][ECHO]["bluetooth_state"] = cached

    async def _signed_out(_login):
        login.status = {"login_successful": False}
        raise AlexapyLoginError("sign-in page")

    async def _test_loggedin():
        if still_logged_in:
            login.status = {"login_successful": True}
        return still_logged_in

    login.test_loggedin = AsyncMock(side_effect=_test_loggedin)
    with (
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        patch.object(
            AlexaAPI, "get_bluetooth", AsyncMock(side_effect=_signed_out)
        ) as get_bluetooth,
    ):
        await msg(connected)
        await hass.async_block_till_done()
        login.test_loggedin.assert_awaited_once_with()
        assert len(relogins) == (0 if still_logged_in else 1)
        assert _dispatched(dispatch, "bluetooth_change") == []
        assert account["devices"]["media_player"][ECHO]["bluetooth_state"] is cached

        # Without a login nothing is read or reported again; with it, reads work.
        state = {"deviceSerialNumber": ECHO, "pairedDeviceList": [{"address": "AA"}]}
        get_bluetooth.reset_mock(side_effect=True)
        get_bluetooth.return_value = {"bluetoothStates": [state]}
        await msg(connected)
        await hass.async_block_till_done()
        assert get_bluetooth.await_count == int(still_logged_in)
        assert len(relogins) == (0 if still_logged_in else 1)

        login.status = {"login_successful": True}
        await msg(connected)
        assert _dispatched(dispatch, "bluetooth_change")[-1] == state
    await captured.close()


@pytest.mark.asyncio
async def test_bluetooth_response_from_replaced_login_is_not_published(hass):
    """A response from an old login cannot overwrite current device metadata."""
    captured, account, _trigger, msg = await _push_setup(hass)
    login = captured.login
    cached = {"deviceSerialNumber": ECHO, "pairedDeviceList": []}
    account["devices"]["media_player"][ECHO]["bluetooth_state"] = cached
    response = {
        "bluetoothStates": [
            {"deviceSerialNumber": ECHO, "pairedDeviceList": [{"address": "AA"}]}
        ]
    }

    async def _replaced_login(_login):
        account["login_obj"] = object()
        return response

    try:
        with (
            patch.object(alexa_media, "async_dispatcher_send") as dispatch,
            patch.object(
                AlexaAPI, "get_bluetooth", AsyncMock(side_effect=_replaced_login)
            ) as get_bluetooth,
        ):
            await msg(
                _message(
                    "PUSH_BLUETOOTH_STATE_CHANGE",
                    {
                        "dopplerId": {"deviceSerialNumber": ECHO},
                        "bluetoothEvent": "DEVICE_CONNECTED",
                        "bluetoothEventSuccess": True,
                    },
                )
            )
            get_bluetooth.assert_awaited_once_with(login)
            assert account["devices"]["media_player"][ECHO]["bluetooth_state"] is cached
            assert _dispatched(dispatch, "bluetooth_change") == []
    finally:
        account["login_obj"] = login
        await captured.close()


@pytest.mark.asyncio
async def test_http2_push_new_device_discovery_and_exclusion(hass):
    captured, account, _trigger, msg = await _push_setup(hass)
    with (
        patch.object(alexa_media, "async_dispatcher_send"),
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            AlexaAPI,
            "get_bluetooth",
            AsyncMock(return_value={"bluetoothStates": []}),
        ),
        patch.object(
            AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        coordinator = account["coordinator"]
        coordinator.async_request_refresh = AsyncMock()
        account["new_devices"] = False
        await msg(
            _message(
                "PUSH_AUDIO_PLAYER_STATE",
                {"dopplerId": {"deviceSerialNumber": SERIAL_NEW}},
            )
        )
        assert account["new_devices"] is True
        coordinator.async_request_refresh.assert_awaited_once()

        account["new_devices"] = False
        coordinator.async_request_refresh.reset_mock()
        account["excluded"][SERIAL_NEW] = {"serialNumber": SERIAL_NEW}
        await msg(
            _message(
                "PUSH_AUDIO_PLAYER_STATE",
                {"dopplerId": {"deviceSerialNumber": SERIAL_NEW}},
            )
        )
        assert account["new_devices"] is False
        coordinator.async_request_refresh.assert_not_awaited()
    await captured.close()


@pytest.mark.asyncio
async def test_http2_open_close_and_error_handlers(hass):
    captured = await capture_setup(hass, http2_client=_FakeHTTP2)
    account = captured.account
    login = captured.login
    client = account["http2"]
    coordinator = account["coordinator"]
    coordinator.async_request_refresh = AsyncMock()

    # Capture without a live connection for the handlers exercised below.
    http2_patch = patch.object(alexa_media, "HTTP2EchoClient", _FakeHTTP2)
    http2_patch.start()
    try:
        await _exercise_open_close_handlers(
            hass, captured, account, login, client, coordinator
        )
    finally:
        http2_patch.stop()
        await captured.close()


async def _exercise_open_close_handlers(
    hass, captured, account, login, client, coordinator
):
    # Open resets error state and records the attempt.
    account["http2error"] = 3
    await client.open_callback()
    assert account["http2error"] == 0
    assert account["http2_lastattempt"] > 0

    # Close is skipped when the login requested closing.
    client = account["http2"]
    login.close_requested = True
    await client.close_callback()
    assert account["http2"] is None
    assert coordinator.async_request_refresh.await_count == 0
    login.close_requested = False

    # Close is skipped while the login is unhealthy.
    account["http2"] = client
    login.status = {"login_successful": False}
    await client.close_callback()
    assert account["http2"] is None
    login.status = {"login_successful": True}

    # Close respects the reconnect delay.
    account["http2"] = client
    account["http2_lastattempt"] = alexa_media.time.time()
    account["http2error"] = 0
    await client.close_callback()
    assert account["http2"] is None
    assert coordinator.async_request_refresh.await_count == 0

    # Reconnecting re-opens http2 and switches the coordinator to a slower poll.
    account["http2_lastattempt"] = 0
    await client.close_callback()
    reconnected = account["http2"]
    assert reconnected is not None
    assert reconnected is not client
    assert coordinator.update_interval == timedelta(seconds=600)
    coordinator.async_request_refresh.assert_awaited_once()

    # Normal errors only increment the counter.
    account["http2error"] = 1
    await client.error_callback(ValueError("oops"))
    assert account["http2error"] == 2
    assert account["http2"] is None

    events = []
    hass.bus.async_listen(
        "alexa_media_relogin_required", lambda event: events.append(event)
    )
    # Login errors force the error counter to give-up and request relogin.
    await client.error_callback(AlexapyLoginError("expired"))
    await hass.async_block_till_done()
    assert account["http2error"] == 5
    assert len(events) == 1
    assert events[0].data["url"] == login.url

    # A closed session also requests relogin.
    account["http2error"] = 0
    login.session.closed = True
    await client.error_callback("closed")
    await hass.async_block_till_done()
    assert account["http2error"] == 5
    assert len(events) == 2
    login.session.closed = False


@pytest.mark.asyncio
async def test_http2_close_retries_exhausted_keeps_polling_interval(hass):
    _FakeHTTP2.run_error = None
    _FakeHTTP2.last = None
    try:
        captured = await capture_setup(hass, http2_client=_FakeHTTP2)
        account = captured.account
        client = account["http2"]
        coordinator = account["coordinator"]
        coordinator.async_request_refresh = AsyncMock()
        account["http2error"] = 0
        account["http2_lastattempt"] = 0
        _FakeHTTP2.run_error = RuntimeError("connect failed")
        # The failed reconnect leaves http2 as None; retries count to five.
        with (
            patch.object(alexa_media.asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(alexa_media, "HTTP2EchoClient", _FakeHTTP2),
        ):
            await client.close_callback()
        assert account["http2error"] == 5
        assert account["http2"] is None
        assert sleep.await_count == 5
        assert coordinator.update_interval == timedelta(seconds=60)
        coordinator.async_request_refresh.assert_awaited_once()
        await captured.close()
    finally:
        _FakeHTTP2.run_error = None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["session_closed", "login_error"])
async def test_http2_connect_aborts_without_client(hass, mode):
    login = _make_login()
    if mode == "session_closed":
        login.session.closed = True
        constructed = []

        def _record_constructor(*_args, **_kwargs):
            constructed.append(True)
            raise RuntimeError("constructor ran for closed session")

        captured = await capture_setup(
            hass, login=login, http2_client=_record_constructor
        )
        assert constructed == []
        assert captured.account["http2"] is None
    else:
        _FakeHTTP2.run_error = AlexapyLoginError("expired")
        _FakeHTTP2.last = None
        try:
            events = []
            hass.bus.async_listen(
                "alexa_media_relogin_required",
                lambda event: events.append(event),
            )
            captured = await capture_setup(hass, login=login, http2_client=_FakeHTTP2)
            await hass.async_block_till_done()
            assert captured.account["http2"] is None
            assert len(events) == 1
            assert events[0].data["url"] == "amazon.com"
        finally:
            _FakeHTTP2.run_error = None
    await captured.close()


@pytest.mark.asyncio
async def test_update_data_account_auth_and_cancel_preconditions(hass):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    update = captured.update_method

    # Missing account returns None.
    with (
        patch.object(alexa_media, "get_account_or_none", return_value=None),
        patch.object(AlexaAPI, "get_devices", AsyncMock()) as get_devices,
    ):
        assert await update() is None
    get_devices.assert_not_awaited()

    # Closed session invalidates connectivity and returns None.
    login.session.closed = True
    with patch.object(AlexaAPI, "get_devices", AsyncMock()) as get_devices:
        assert await update() is None
    get_devices.assert_not_awaited()
    assert alexa_media.connectivity_state(account).account_available is False
    login.session.closed = False

    events = []
    hass.bus.async_listen(
        "alexa_media_relogin_required", lambda event: events.append(event)
    )
    for error in (
        AlexapyLoginError("expired"),
        JSONDecodeError("bad", "", 0),
    ):
        events.clear()
        with ExitStack() as stack:
            for item in _api_patches(get_devices=AsyncMock(side_effect=error)):
                stack.enter_context(item)
            assert await update() is None
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0].data["url"] == login.url

    # Cancellation propagates out of the gather.
    with ExitStack() as stack:
        for item in _api_patches(
            get_devices=AsyncMock(side_effect=asyncio.CancelledError)
        ):
            stack.enter_context(item)
        with pytest.raises(asyncio.CancelledError):
            await update()
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_login", [False, True])
async def test_update_data_login_error_after_newer_routing(hass, replace_login):
    """A newer routing publication cannot hide failure of its login owner."""
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    routing = alexa_media.discovery_routing(account)
    connectivity = alexa_media.connectivity_state(account)
    generation = connectivity.authentication_generation
    events = []
    hass.bus.async_listen(
        "alexa_media_relogin_required", lambda event: events.append(event)
    )

    async def fail_after_newer_publication(*_args, **_kwargs):
        routing.publish(account, routing.sequence + 2, [], set(), {})
        login.status["login_successful"] = False
        if replace_login:
            account["login_obj"] = _make_login()
        raise AlexapyLoginError("expired")

    try:
        with ExitStack() as stack:
            for item in _api_patches(
                get_devices=AsyncMock(side_effect=fail_after_newer_publication)
            ):
                stack.enter_context(item)
            await captured.update_method()
        await hass.async_block_till_done()
        assert len(events) == (0 if replace_login else 1)
        assert connectivity.authentication_generation == generation + (
            0 if replace_login else 1
        )
        if not replace_login:
            assert events[0].data["url"] == login.url
    finally:
        await captured.close()


@pytest.mark.asyncio
async def test_update_data_cached_devices_enrichment_and_timeout_fallback(hass):
    metrics = MagicMock()
    cached = _device(ECHO, "Kitchen", ("MUSIC_SKILL", "TIMERS_AND_ALARMS"))
    captured = await capture_setup(
        hass,
        metrics=metrics,
        account_values={"new_devices": False},
    )
    account = captured.account
    login = captured.login
    entity = MagicMock(enabled=True)
    entity.refresh = AsyncMock()
    account["entities"]["media_player"][ECHO] = entity
    account["devices"]["media_player"][ECHO] = {"ascending_alarm": True}
    routing = alexa_media.discovery_routing(account)
    metadata = routing.device_metadata
    metadata.inventory(metadata.begin(), [cached])
    metrics.api_cache.get.return_value = (routing.owner, [cached])
    account["auth_info"] = {"authenticated": True}

    async def _blocking_bluetooth(*_args, **_kwargs):
        await asyncio.Event().wait()

    devices_mock = AsyncMock(return_value=[])
    patches = _api_patches(
        get_devices=devices_mock,
        get_bluetooth=AsyncMock(side_effect=_blocking_bluetooth),
        get_device_preferences=AsyncMock(
            return_value={
                "devicePreferences": [
                    {
                        "deviceSerialNumber": ECHO,
                        "locale": "en-US",
                        "timeZoneId": "UTC",
                    }
                ]
            }
        ),
        get_dnd_state=AsyncMock(
            return_value={
                "doNotDisturbDeviceStatusList": [
                    {"deviceSerialNumber": ECHO, "enabled": True}
                ]
            }
        ),
        get_ascending_alarm_states=AsyncMock(return_value=None),
        get_notification_states=AsyncMock(
            return_value=[
                {
                    "deviceSerialNumber": ECHO,
                    "volumeLevel": 40,
                    "softwareVersion": "2",
                }
            ]
        ),
        get_network_details=AsyncMock(return_value={}),
    )
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        stack.enter_context(patch.object(alexa_media.asyncio, "sleep", AsyncMock()))
        stack.enter_context(patch.object(alexa_media, "PER_TASK_API_TIMEOUT", 0.01))
        async with asyncio.timeout(1):
            result = await captured.update_method()
        await _finish_update(captured)

    assert result == {}
    # The cached path never fetches devices again.
    devices_mock.assert_not_awaited()
    metrics.api_cache.get.assert_called_with(
        f"{EMAIL}_{captured.entry.entry_id}_devices"
    )
    metrics.api_cache.cache_set.assert_not_called()
    stored = account["devices"]["media_player"][ECHO]
    assert stored["locale"] == "en-US"
    assert stored["timeZoneId"] == "UTC"
    assert stored["dnd"] is True
    assert stored["ascending_alarm"] is True
    assert stored["notification_volume"] == 40
    assert stored["notification_software_version"] == "2"
    assert stored["auth_info"] == {"authenticated": True}
    assert account["devices"]["switch"][ECHO]["dnd"] is True
    assert account["devices"]["number"][ECHO]["notification_volume"] is True
    entity.refresh.assert_awaited_once_with(stored, skip_api=True)
    assert "locale" not in cached
    assert account["first_run"] is False
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option_key", "option_value", "excluded_name", "kept_name"),
    [
        (CONF_INCLUDE_DEVICES, "Kitchen", "Garage", "Kitchen"),
        (CONF_EXCLUDE_DEVICES, "Garage", "Garage", "Kitchen"),
    ],
)
async def test_update_data_include_exclude_filters(
    hass, option_key, option_value, excluded_name, kept_name
):
    captured = await capture_setup(
        hass,
        entry_options={option_key: option_value},
        account_values={"new_devices": False},
    )
    account = captured.account
    excluded_device = _device("GEXCLUDED", excluded_name)
    excluded_device["appDeviceList"] = [{"serialNumber": "GAPPCHILD"}]
    kept_device = _device("GKEPT", kept_name)
    devices_mock = AsyncMock(return_value=[kept_device, excluded_device])
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock()
    ) as forward:
        await _run_update(
            captured,
            hass,
            extra=[patch.object(AlexaAPI, "get_devices", devices_mock)],
        )

    assert "GEXCLUDED" in account["excluded"]
    assert "GAPPCHILD" in account["excluded"]
    assert "GEXCLUDED" not in account["devices"]["media_player"]
    assert "GKEPT" in account["devices"]["media_player"]
    forward.assert_awaited_once_with(captured.entry, ALEXA_COMPONENTS)
    assert account["new_devices"] is False
    await captured.close()


@pytest.mark.asyncio
async def test_update_data_capability_filter_and_platform_timeout(hass):
    captured = await capture_setup(hass)
    account = captured.account
    lacking = _device("GNOCAP", "TV", capabilities=["SOMETHING"])
    good = _device(ECHO, "Kitchen")

    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock()
    ) as forward:
        await _run_update(
            captured,
            hass,
            extra=[
                patch.object(
                    AlexaAPI,
                    "get_devices",
                    AsyncMock(return_value=[lacking, good]),
                )
            ],
        )
    assert "GNOCAP" not in account["devices"]["media_player"]
    assert ECHO in account["devices"]["media_player"]
    forward.assert_awaited_once_with(captured.entry, ALEXA_COMPONENTS)

    # A new device triggers platform loading; a timeout becomes ConfigEntryNotReady.
    account["entities"]["media_player"].clear()
    with (
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=alexa_media.TimeoutException("slow")),
        ),
    ):
        with pytest.raises(ConfigEntryNotReady, match="Timeout while loading"):
            await _run_update(
                captured,
                hass,
                extra=[
                    patch.object(
                        AlexaAPI,
                        "get_devices",
                        AsyncMock(return_value=[_device(SERIAL_NEW, "New Echo")]),
                    )
                ],
            )
    await captured.close()


@pytest.mark.asyncio
async def test_update_data_network_discovery_discards_initial_entity_poll(hass):
    captured = await capture_setup(hass, account_values={"new_devices": False})
    account = captured.account
    sensor = MagicMock(enabled=True, alexa_entity_id="sensor.temp")
    account["entities"]["sensor"]["S1"] = {"Temperature": sensor}
    network_details = [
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
    entity_data_calls = 0

    async def _entity_state(*_args, **_kwargs):
        nonlocal entity_data_calls
        entity_data_calls += 1
        if entity_data_calls == 1:
            return {"sensor.temp": []}
        await asyncio.Event().wait()

    entity_data = AsyncMock(side_effect=_entity_state)
    with (
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(alexa_media, "ENTITY_POLL_TIMEOUT", 0.01),
    ):
        async with asyncio.timeout(1):
            result = await _run_update(
                captured,
                hass,
                extra=[
                    patch.object(
                        AlexaAPI,
                        "get_devices",
                        AsyncMock(return_value=[_device(ECHO, "Kitchen")]),
                    ),
                    patch.object(
                        AlexaAPI,
                        "get_network_details",
                        AsyncMock(return_value=network_details),
                    ),
                    patch.object(alexa_media, "get_entity_data", entity_data),
                ],
            )

    assert result == {}
    assert account["should_get_network"] is False
    assert entity_data.await_count == 2
    assert entity_data.await_args_list[0].args[1] == ["sensor.temp"]
    assert entity_data.await_args_list[1].args[1] == []
    await captured.close()


@pytest.mark.asyncio
async def test_update_data_oauth_persistence_and_last_called_poll_fallback(hass):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    login.access_token = "access"  # nosec B105
    login.refresh_token = "refresh"  # nosec B105
    login.expires_in = 3600
    login.mac_dms = "mac"
    login.code_verifier = "verifier"
    login.authorization_code = "code"
    trigger = account.get("last_called_probe_trigger")
    account["last_called_probe_trigger"] = None
    account["first_run"] = True

    created = []
    original_create = hass.async_create_background_task

    def _record(target, name, *args, **kwargs):
        task = original_create(target, name, *args, **kwargs)
        created.append((name, task))
        return task

    background = AsyncMock()
    with patch.object(
        hass,
        "async_create_background_task",
        side_effect=_record,
    ):
        await _run_update(
            captured,
            hass,
            extra=[
                patch.object(
                    alexa_media, "_async_update_last_called_global", background
                )
            ],
        )
        for _name, task in created:
            await task

    assert captured.entry.data[CONF_OAUTH] == {
        "access_token": "access",  # nosec B105
        "refresh_token": "refresh",  # nosec B105
        "expires_in": 3600,
        "mac_dms": "mac",
        "code_verifier": "verifier",
        "authorization_code": "code",
    }
    background.assert_awaited_once_with(hass, login, EMAIL)
    assert account["first_run"] is False
    poll_names = [name for name, _ in created]
    assert any(name.startswith(f"{DOMAIN}_last_called_poll_") for name in poll_names)

    # With a probe trigger, polling is routed through the trigger.
    account["last_called_probe_trigger"] = trigger
    account["first_run"] = True
    trigger_mock = MagicMock()
    account["last_called_probe_trigger"] = trigger_mock
    await _run_update(captured, hass)
    trigger_mock.assert_called_once_with("POLL_REFRESH", None)
    assert account["first_run"] is False

    # A healthy push connection skips polling on incremental refreshes.
    account["http2"] = SimpleNamespace(
        client=SimpleNamespace(is_closed=False), last_activity=None
    )
    account["http2error"] = 0
    account["last_push_activity"] = alexa_media.time.time()
    account["first_run"] = False
    trigger_mock.reset_mock()
    await _run_update(captured, hass)
    trigger_mock.assert_not_called()
    await captured.close()


@pytest.mark.asyncio
async def test_update_data_background_notifications_retry_and_cooldown(hass):
    captured = await capture_setup(hass)
    account = captured.account
    notifications = [
        {
            "deviceSerialNumber": ECHO,
            "type": "MusicAlarm",
            "notificationIndex": "1",
            "originalDate": "2026-01-02",
            "originalTime": "07:30",
            "status": "ON",
            "version": "1",
        }
    ]
    patch_object = patch.object(alexa_media, "NOTIFICATION_COOLDOWN", 0)
    get_notifications = AsyncMock(
        side_effect=[
            AlexapyConnectionError("down"),
            notifications,
        ]
    )
    with patch_object:
        await _run_update(
            captured,
            hass,
            extra=[patch.object(AlexaAPI, "get_notifications", get_notifications)],
        )
    assert get_notifications.await_count == 2
    assert account["notifications"][ECHO]["Alarm"]["1"]["date_time"] == (
        "2026-01-02 07:30"
    )

    # Both attempts failing is logged without raising.
    get_notifications = AsyncMock(side_effect=AlexapyConnectionError("down"))
    with patch.object(alexa_media, "NOTIFICATION_COOLDOWN", 0):
        await _run_update(
            captured,
            hass,
            extra=[patch.object(AlexaAPI, "get_notifications", get_notifications)],
        )
    assert get_notifications.await_count == 2
    assert account["notifications"][ECHO]["Alarm"]["1"]["date_time"] == (
        "2026-01-02 07:30"
    )

    # Inside the cooldown the poll is skipped entirely.
    account["last_notif_poll"] = alexa_media.time.time()
    get_notifications = AsyncMock(return_value=notifications)
    await _run_update(
        captured,
        hass,
        extra=[patch.object(AlexaAPI, "get_notifications", get_notifications)],
    )
    get_notifications.assert_not_awaited()
    await captured.close()


@pytest.mark.asyncio
async def test_setup_alexa_reuses_existing_coordinator_and_probe_worker(hass):
    captured = await capture_setup(hass, http2_client=_FakeHTTP2)
    account = captured.account
    entry = captured.entry
    login = captured.login
    coordinator = account["coordinator"]
    trigger = account["last_called_probe_trigger"]

    original_create = hass.async_create_background_task

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(
            hass,
            "async_create_background_task",
            side_effect=intercept_last_called_setup(original_create),
        ),
        patch.object(alexa_media, "HTTP2EchoClient", _FakeHTTP2),
        pytest.raises(_StopSetup),
    ):
        await alexa_media.setup_alexa(hass, entry, login)

    assert account["last_called_probe_trigger"] is trigger
    assert coordinator.update_interval == timedelta(seconds=600)
    await captured.close()


def _record(serial, ts, summary, response="okay", utterance="GENERAL"):
    return {
        "deviceSerialNumber": serial,
        "creationTimestamp": ts,
        "description": {"summary": summary},
        "alexaResponse": response,
        "utteranceType": utterance,
    }


async def _wait_for(condition, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


async def _stop_worker(account):
    task = account.get("last_called_probe_task")
    if task is not None and not task.done():
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _worker_patches(history, last_device):
    return [
        patch.object(AlexaAPI, "get_customer_history_records", history),
        patch.object(AlexaAPI, "get_last_device_serial", last_device),
        patch.object(alexa_media, "LAST_CALLED_DEBOUNCE_S", 0.0),
        patch.object(alexa_media, "LAST_CALLED_RETRY_DELAY_S", 0.0),
        patch.object(alexa_media, "LAST_CALLED_SUCCESS_PACE_S", 0.0),
    ]


@pytest.mark.asyncio
async def test_probe_worker_queued_activity_and_global_refresh(hass):
    captured = await capture_setup(hass, debug=True)
    account = captured.account
    login = captured.login
    trigger = account["last_called_probe_trigger"]
    account["entities"]["media_player"][ECHO] = MagicMock(entity_id="media_player.edge")
    account["devices"]["media_player"][ECHO] = _device(ECHO, "Edge")
    events = []
    hass.bus.async_listen(
        "alexa_media_voice_command", lambda event: events.append(event)
    )
    history = AsyncMock(
        return_value=[
            _record(ECHO, 1_120_500, "what time is it", response="it is noon")
        ]
    )
    last_device = AsyncMock(
        return_value={
            "serialNumber": ECHO,
            "timestamp": 1_200_000,
            "summary": "hello again",
        }
    )
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command="PUSH_VOLUME_CHANGE",
    )
    with ExitStack() as stack:
        for item in _worker_patches(history, last_device):
            stack.enter_context(item)
        try:
            trigger("PUSH_VOLUME_CHANGE", 1_000_000)
            await _wait_for(
                lambda: account.get("last_called")
                and account["last_called"]["summary"] == "what time is it"
                and not account["last_called_activity_queue"]
            )
            await hass.async_block_till_done()
            assert account["last_called"] == {
                "serialNumber": ECHO,
                "timestamp": 1_120_500_000,
                "summary": "what time is it",
                "response": "it is noon",
            }
            assert account["last_called_last_pushed_activity"][ECHO] == 1_120_500
            assert account["last_called_probe_trigger_ts"] == 0
            assert not account["last_called_probe_event"].is_set()
            assert events and events[0].data["entity_id"] == "media_player.edge"
            assert events[0].data["summary"] == "what time is it"
            assert events[0].data["timestamp"] == 1_120_500

            # A manual refresh with an empty queue reads the last device directly.
            trigger("GLOBAL_REFRESH", None)
            await _wait_for(
                lambda: account.get("last_called")
                and account["last_called"]["summary"] == "hello again"
            )
            last_device.assert_awaited_once_with(
                login, items=alexa_media.LAST_CALLED_ITEMS
            )
            assert account["last_called_probe_trigger_ts"] == 0
        finally:
            await _stop_worker(account)
    await captured.close()


@pytest.mark.asyncio
async def test_probe_worker_none_and_unexpected_history_results(hass):
    captured = await capture_setup(hass, debug=True)
    account = captured.account
    trigger = account["last_called_probe_trigger"]
    account["entities"]["media_player"][ECHO] = MagicMock()
    history = AsyncMock(side_effect=[None, {"not": "a-list"}, []])
    last_device = AsyncMock()
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command="PUSH",
    )
    patches = _worker_patches(history, last_device)
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        try:
            trigger("PUSH", 1_000_000)
            await _wait_for(lambda: history.await_count >= 3)
            await _wait_for(
                lambda: account["last_called_probe_event"].is_set() is False
            )
            assert history.await_count == 3
            assert [
                item["serial"] for item in account["last_called_activity_queue"]
            ] == [ECHO]
            last_device.assert_not_awaited()
        finally:
            await _stop_worker(account)
    await captured.close()


@pytest.mark.asyncio
async def test_probe_worker_type_error_backs_off_without_rearming(hass):
    captured = await capture_setup(hass)
    account = captured.account
    trigger = account["last_called_probe_trigger"]
    account["entities"]["media_player"][ECHO] = MagicMock()
    history = AsyncMock(side_effect=TypeError("bad header"))
    last_device = AsyncMock()
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command="PUSH",
    )
    patches = _worker_patches(history, last_device)
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        try:
            trigger("PUSH", 1_000_000)
            await _wait_for(
                lambda: account["last_called_probe_next_allowed"]
                > alexa_media.time.monotonic()
            )
            assert history.await_count == 1
            assert account["last_called_activity_queue"]
            assert not account["last_called_probe_event"].is_set()
        finally:
            await _stop_worker(account)
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expects_relogin"),
    [
        (AlexapyTooManyRequestsError("rate"), False),
        (AlexapyLoginError("login"), True),
        (AlexapyConnectionError("down"), False),
    ],
)
async def test_probe_worker_history_errors_set_backoff(hass, error, expects_relogin):
    captured = await capture_setup(hass)
    account = captured.account
    trigger = account["last_called_probe_trigger"]
    account["entities"]["media_player"][ECHO] = MagicMock()
    history = AsyncMock(side_effect=error)
    last_device = AsyncMock()
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command="PUSH",
    )
    patches = _worker_patches(history, last_device)
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        report = stack.enter_context(
            patch.object(alexa_media, "report_relogin_required")
        )
        try:
            trigger("PUSH", 1_000_000)
            await _wait_for(lambda: history.await_count >= 1)
            await _wait_for(
                lambda: account["last_called_probe_next_allowed"]
                > alexa_media.time.monotonic()
            )
            if isinstance(error, AlexapyTooManyRequestsError):
                assert account["last_called_probe_backoff_s"] > 0
            else:
                assert account["last_called_probe_backoff_s"] == 0
            assert report.called is expects_relogin
        finally:
            await _stop_worker(account)
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback_error",
    [
        None,
        AlexapyLoginError("login"),
        AlexapyConnectionError("down"),
        AlexapyTooManyRequestsError("rate"),
    ],
)
async def test_probe_worker_refresh_falls_back_to_last_device(hass, fallback_error):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    trigger = account["last_called_probe_trigger"]
    account["entities"]["media_player"][ECHO] = MagicMock()
    history = AsyncMock(return_value=[])
    fallback = {
        "serialNumber": ECHO,
        "timestamp": 1_500_000,
        "summary": "fallback result",
    }
    if fallback_error is None:
        last_device = AsyncMock(return_value=fallback)
    else:
        last_device = AsyncMock(side_effect=fallback_error)
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command="PUSH",
    )
    patches = _worker_patches(history, last_device)
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        report = stack.enter_context(
            patch.object(alexa_media, "report_relogin_required")
        )
        try:
            trigger("GLOBAL_REFRESH", None)
            await _wait_for(lambda: history.await_count >= 3)
            if fallback_error is None:
                await _wait_for(
                    lambda: account.get("last_called")
                    and account["last_called"]["summary"] == "fallback result"
                )
                assert account["last_called_activity_queue"] == []
                last_device.assert_awaited_once_with(
                    login, items=alexa_media.LAST_CALLED_ITEMS
                )
            else:
                await _wait_for(
                    lambda: account["last_called_probe_trigger_ts"] == 0
                    and not account["last_called_probe_event"].is_set()
                )
                assert account["last_called"] is None
                assert account["last_called_activity_queue"] == []
                assert report.called is isinstance(fallback_error, AlexapyLoginError)
        finally:
            await _stop_worker(account)
    await captured.close()
