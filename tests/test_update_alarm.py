"""Regression tests for editing existing tone and music alarms."""

import asyncio
from contextlib import ExitStack, asynccontextmanager
import copy
import datetime
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiohttp import ClientPayloadError, ClientResponseError
from alexapy import AlexaAPI, AlexapyLoginError
from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
from homeassistant.core import is_callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
import pytest
from test_alarm_services import (
    ALARM,
    DEVICE_TYPE,
    ENTITY_ID,
    NOW,
    RECURRING_ALARM,
    SERIAL,
    call,
    make_services,
)
import voluptuous as vol

import custom_components.alexa_media as integration
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.sensor import AlarmSensor, TimerSensor
from custom_components.alexa_media.services import UPDATE_ALARM_SCHEMA
from custom_components.alexa_media.switch import AlarmSwitch


@pytest.fixture(autouse=True)
def frozen_update_time():
    """Keep schedule calculations deterministic."""
    with patch(
        "custom_components.alexa_media.services.dt_util.now",
        return_value=NOW.replace(tzinfo=datetime.UTC),
    ):
        yield


def services_with_timezone(alarm):
    """Provide device preferences for alarm edits."""
    services, login, refresh = make_services(alarm)
    get_account(services.hass, login.email)["devices"]["media_player"][SERIAL] = {
        "deviceType": DEVICE_TYPE,
        "timeZoneId": "UTC",
    }
    services._verify_alarm = AsyncMock()
    return services, login, refresh


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize("music", [False, True])
@pytest.mark.parametrize(
    "days,expected",
    [
        (None, ["MO", "TU", "WE", "TH", "FR"]),
        ([], None),
        (["tue", "sat"], ["TU", "SA"]),
    ],
)
async def test_registered_update_preserves_alarm(status, music, days, expected):
    """Edit through the registered handler and real AlexaPy payload builder."""
    alarm = {
        **RECURRING_ALARM,
        "status": status,
        "type": "MusicAlarm" if music else "Alarm",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001" if music else None,
        "musicEntity": "Radio Bielefeld" if music else None,
        "provider": None,
        "version": "3613",
        "rRuleData": None,
    }
    original = copy.deepcopy(alarm)
    services, login, refresh = services_with_timezone(alarm)
    del services._verify_alarm
    await services.register()
    registered = {
        args[1]: (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
    }
    handler, schema = registered["update_alarm"]
    data = {"alarm_id": alarm["id"], "time": "08:30:00"}
    if days is not None:
        data["days"] = days
    response = MagicMock(status=204)
    with (
        patch.object(
            AlexaAPI,
            "get_notifications",
            return_value=[{**alarm, "deviceSerialNumber": SERIAL}],
        ),
        patch.object(
            AlexaAPI, "_alarm_request", new=AsyncMock(return_value=response)
        ) as request,
    ):
        assert await handler(
            MagicMock(context=call().context, data=schema(call(**data).data))
        )
    args = request.await_args_list[0].args
    assert args[:3] == ("put", login, "/idx-1")
    payload = args[3]
    assert payload["trigger"]["scheduledTime"] == "2026-10-20T08:30:00"
    recurrence = payload["trigger"].get("recurrence")
    assert (recurrence["byDay"] if recurrence else None) == expected
    asset = "MUSIC-" + alarm["musicAlarmId"] if music else alarm["sound"]["id"]
    assert payload["assets"] == [{"type": "TONE", "assetId": asset}]
    assert request.await_count == (2 if status == "OFF" else 1)
    if status == "OFF":
        assert request.await_args_list[1].args == ("put", login, "/idx-1/cancel")
    assert refresh.called
    assert alarm == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "SNOOZED"},
        {"notificationIndex": None},
        {"sound": {}},
        {"recurringPattern": "UNKNOWN"},
        {"type": "MusicAlarm", "musicEntity": "Radio Bielefeld"},
    ],
)
async def test_invalid_alarm_never_calls_api(changes):
    """Reject incomplete metadata before the first write."""
    services, _, refresh = services_with_timezone({**RECURRING_ALARM, **changes})
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        with pytest.raises(ServiceValidationError):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
    update.assert_not_called()
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize(
    "failure",
    [
        False,
        AlexapyConnectionError,
        AlexapyTooManyRequestsError,
        TimeoutError,
        asyncio.CancelledError,
    ],
)
async def test_failed_update_restores_disabled(status, failure):
    """Restore OFF after an uncertain or refused update and surface the error."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": status})

    async def timeout(*_args):
        """Let a real bounded wait expire while the request is pending."""
        await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)

    effect = timeout if failure is TimeoutError else failure
    kwargs = {"return_value": False} if failure is False else {"side_effect": effect}
    with (
        patch.object(AlexaAPI, "update_alarm", new=AsyncMock(**kwargs)),
        patch.object(
            AlexaAPI, "disable_alarm", new=AsyncMock(return_value=True)
        ) as disable,
        pytest.raises(
            asyncio.CancelledError
            if failure is asyncio.CancelledError
            else HomeAssistantError
        ),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    assert disable.await_count == int(
        status == "OFF" and failure is not AlexapyTooManyRequestsError
    )


@pytest.mark.asyncio
async def test_restore_failure_is_explicit():
    """Warn that a disabled alarm may now be active if the second write fails."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    with (
        patch.object(AlexaAPI, "update_alarm", new=AsyncMock(return_value=True)),
        patch.object(AlexaAPI, "disable_alarm", new=AsyncMock(return_value=False)),
        pytest.raises(HomeAssistantError, match="may be enabled"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))


@pytest.mark.asyncio
async def test_permission_denial_and_missing_alarm():
    """Reject unauthorized requests and cross-device IDs before API invocation."""
    services, _, _ = services_with_timezone(RECURRING_ALARM)
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        services._check_entity_permissions = AsyncMock(side_effect=Unauthorized)
        with pytest.raises(Unauthorized):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        services._check_entity_permissions = AsyncMock()
        with pytest.raises(ServiceValidationError):
            await services.update_alarm(
                call(alarm_id="OTHER-SERIAL-idx-1", time=datetime.time(8, 30))
            )
    update.assert_not_called()


@pytest.mark.asyncio
async def test_one_off_future_date_is_kept():
    """Keep an explicitly dated future alarm when days is omitted."""
    services, _, _ = services_with_timezone(
        {**ALARM, "status": "ON", "originalDate": "2026-10-25"}
    )
    with patch.object(
        AlexaAPI, "update_alarm", new=AsyncMock(return_value=True)
    ) as update:
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    assert update.await_args.args[2:4] == ("2026-10-25T08:30:00", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("minute", [3, 5])
@pytest.mark.parametrize("status", ["ON", "OFF"])
async def test_alarm_edit_too_close_is_rejected(minute, status):
    """Reserve time for a concurrent disable even when initially active."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": status})
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        with pytest.raises(ServiceValidationError, match="five minutes"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(7, minute))
            )
    update.assert_not_called()


def test_schema_keeps_omitted_days_distinct():
    """Preserve the distinction between an omitted recurrence and an empty list."""
    data = UPDATE_ALARM_SCHEMA(call(alarm_id="idx-1", time="08:30").data)
    assert "days" not in data
    assert UPDATE_ALARM_SCHEMA({**data, "days": []})["days"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("date", [None, "invalid"])
async def test_one_off_missing_date_is_rejected(date):
    """Avoid replacing an unrecognized one-off date with an invented one."""
    services, _, _ = services_with_timezone({**ALARM, "originalDate": date})
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        with pytest.raises(ServiceValidationError, match="original date"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
    update.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_restoration_recovers_from_login_failure():
    """Recover the intermittent 401 observed while cancelling a live test alarm."""
    services, login, refresh = services_with_timezone(
        {**RECURRING_ALARM, "status": "OFF"}
    )
    login.test_loggedin = AsyncMock(return_value=True)
    with (
        patch.object(AlexaAPI, "update_alarm", new=AsyncMock(return_value=True)),
        patch.object(
            AlexaAPI,
            "disable_alarm",
            new=AsyncMock(side_effect=[AlexapyLoginError("Unauthorized"), True]),
        ) as disable,
        patch(
            "custom_components.alexa_media.services.asyncio.sleep", new=AsyncMock()
        ) as sleep,
    ):
        assert await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30))
        )
    assert disable.await_count == 2
    sleep.assert_awaited_once_with(1)
    assert refresh.called


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize("zone", [None, "Invalid/Zone", "/invalid", 123])
@pytest.mark.parametrize("recurring", [False, True])
async def test_edit_requires_echo_timezone(zone, recurring, status):
    """HA at 06:59 UTC cannot safely assume a Berlin 08:01 alarm is an hour away."""
    alarm = {
        **(RECURRING_ALARM if recurring else ALARM),
        "originalDate": "2027-01-15",
        "status": status,
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001",
        "provider": None,
    }
    services, login, refresh = services_with_timezone(alarm)
    device = {"deviceType": DEVICE_TYPE}
    if zone is not None:
        device["timeZoneId"] = zone
    get_account(services.hass, login.email)["devices"]["media_player"][SERIAL] = device
    await services.register()
    handler, schema = next(
        (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
        if args[1] == "update_alarm"
    )
    request = call(alarm_id=alarm["id"], time="08:01:00")
    request.data = schema(request.data)
    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now",
            return_value=datetime.datetime(2027, 1, 15, 6, 59, tzinfo=datetime.UTC),
        ) as now,
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        patch.object(AlexaAPI, "disable_alarm", return_value=True) as cancel,
        pytest.raises(ServiceValidationError, match="timezone"),
    ):
        await handler(request)
    now.assert_not_called()
    update.assert_not_called()
    cancel.assert_not_called()
    refresh.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_alarm_spring_forward():
    """Two elapsed minutes across a DST gap are still too close."""
    services, login, _ = services_with_timezone(ALARM)
    zone = ZoneInfo("America/New_York")
    account = get_account(services.hass, login.email)
    account["devices"]["media_player"][SERIAL] = {"timeZoneId": zone.key}
    now = datetime.datetime(2027, 3, 14, 1, 59, tzinfo=zone)
    with (
        patch("custom_components.alexa_media.services.dt_util.now", return_value=now),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        patch.object(AlexaAPI, "disable_alarm", return_value=True),
        pytest.raises(ServiceValidationError, match="five minutes"),
    ):
        await services.update_alarm(
            call(alarm_id=ALARM["id"], time=datetime.time(3, 1))
        )
    update.assert_not_called()


@asynccontextmanager
async def notification_workers():
    """Run the account's coordinator and notification worker with fake I/O."""
    alarm = {
        **RECURRING_ALARM,
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001",
        "provider": None,
    }
    services, login, _ = services_with_timezone(alarm)
    hass = services.hass
    login.url = "amazon.com"
    login.close_requested = login.session.closed = False
    login.status = {"login_successful": True}
    account = get_account(hass, login.email)
    entry = MagicMock(data={"email": login.email, "url": login.url}, options={})
    hass.async_create_task = asyncio.create_task
    hass.async_create_background_task.side_effect = lambda coro, *_: coro.close()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    with (
        patch.object(integration, "_register_account_device"),
        patch.object(integration, "get_metrics", return_value=None),
        patch.object(integration, "publish_authentication"),
        patch.object(integration, "HTTP2EchoClient", side_effect=RuntimeError),
        patch.object(
            integration, "AlexaMediaCoordinator", return_value=coordinator
        ) as factory,
        patch.object(integration, "async_dispatcher_send"),
        patch.object(integration, "NOTIFY_REFRESH_BACKOFF", 0),
    ):
        await integration.setup_alexa(hass, entry, login)
        yield services, login, account, alarm, factory.call_args.kwargs["update_method"]


@pytest.mark.asyncio
@pytest.mark.parametrize("throttled", [False, True])
async def test_refresh_during_fetch(throttled):
    """The same Echo can request restoration while the ON snapshot is in flight."""
    async with notification_workers() as (services, login, account, alarm, _):
        hass = services.hass
        schedule = account["schedule_notifications_refresh"]

        async def fetch(_login):
            if throttled and request.await_count == 1:
                return None
            if request.await_count == 1 + int(throttled):
                schedule(hass, login.email, SERIAL, "update_alarm_restore_disabled")
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await services.update_alarm(
                        call(alarm_id="idx-1", time=datetime.time(8, 30))
                    )
                return [alarm.copy()]
            return [{**alarm, "status": "OFF"}]

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as request:
            schedule(hass, login.email, SERIAL, "update_alarm")
            await account["notifications_refresh_task"]
        assert request.await_count == 2 + int(throttled)
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
        assert not account["notifications_pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delay",
    [
        "settling",
        "response",
        "worker",
        "same",
        "timer_push",
        "reminder_push",
        "pending_timer_push",
        "removed",
        "push",
        "no_edit",
        "failed_worker",
        "recovered",
        "old_id",
        "omission",
    ],
)
async def test_delayed_periodic_snapshot(delay):
    """A poll started before a weekend edit must not undo the new recurrence."""
    async with notification_workers() as (services, login, account, alarm, poll):
        hass = services.hass
        account["new_devices"] = False
        account["should_get_network"] = False
        login.save_cookiefile = AsyncMock()
        started = asyncio.Event()
        release = asyncio.Event()
        finish_worker = asyncio.Event()
        weekend = {
            **alarm,
            "recurringPattern": "XXXX-WE",
            "originalTime": "08:30:00.000",
        }

        serial = SERIAL if delay in ("same", "removed", "push") else "other"
        timer = {
            "type": "Timer",
            "remainingTime": 30000,
            "id": "tea",
            "notificationIndex": "t1",
            "deviceSerialNumber": serial,
            "status": "ON",
        }
        reminder = {
            **timer,
            "type": "Reminder",
            "notificationIndex": "r1",
            "id": "rem",
            "alarmTime": 1822222222000,
        }

        if delay == "removed":
            account["notifications"][SERIAL].update(
                Timer={"t1": timer}, Reminder={"r1": reminder}, timer_timestamp=NOW
            )

        async def settle(seconds):
            if delay == "settling":
                started.set()
                await release.wait()

        async def fetch(_login):
            if not started.is_set():
                started.set()
                await release.wait()
                if delay == "omission":
                    return [{**alarm, "version": "44", "status": "OFF"}]
                if delay in ("old_id", "removed"):
                    return [alarm.copy()]
                if delay in ("timer_push", "reminder_push", "pending_timer_push"):
                    return [{**alarm, "version": "44", "status": "OFF"}]
                return [{**alarm, "originalTime": "06:45:00.000"}, timer, reminder]
            if delay in (
                "worker",
                "same",
                "removed",
                "push",
                "timer_push",
                "reminder_push",
                "pending_timer_push",
            ):
                await finish_worker.wait()
            if delay == "omission":
                return [None, {**alarm, "id": "sibling", "deviceSerialNumber": "other"}]
            if delay == "failed_worker":
                return None
            return [weekend.copy()]

        def background(coro, name, **kwargs):
            if name.endswith("_notifications_init"):
                return asyncio.create_task(coro)
            coro.close()

        def schedule(hass, email, device_serial, reason, url, **kwargs):
            account["schedule_notifications_refresh"](
                hass, email, device_serial, reason, **kwargs
            )

        services._functions["schedule_notifications_refresh"] = schedule
        hass.async_create_background_task.side_effect = background
        with ExitStack() as stack:
            clock = stack.enter_context(
                patch.object(integration, "asyncio", wraps=asyncio)
            )
            clock.sleep = settle
            clock.TimeoutError = asyncio.TimeoutError
            clock.CancelledError = asyncio.CancelledError
            for name in (
                "get_bluetooth",
                "get_device_preferences",
                "get_dnd_state",
                "get_notification_states",
                "get_ascending_alarm_states",
                "get_devices_gql",
            ):
                stack.enter_context(patch.object(AlexaAPI, name, return_value=[]))
            stack.enter_context(
                patch.object(integration, "_async_get_devices", return_value=[])
            )
            stack.enter_context(
                patch.object(integration, "_existing_serials", return_value=[])
            )
            stack.enter_context(patch.object(integration, "dr"))
            stack.enter_context(
                patch.object(integration, "_push_healthy", return_value=True)
            )
            account["first_run"] = False
            reads = stack.enter_context(
                patch.object(AlexaAPI, "get_notifications", side_effect=fetch)
            )
            send = stack.enter_context(
                patch.object(
                    AlexaAPI, "_alarm_request", return_value=MagicMock(status=204)
                )
            )
            if delay in ("recovered", "pending_timer_push"):
                account["notifications_pending"].add(SERIAL)
            await poll()
            task = account["notifications_init_task"]
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                if delay == "omission":
                    alarm["version"] = "42"
                    with patch.object(integration, "NOTIFY_REFRESH_MAX_RETRIES", 0):
                        account["schedule_notifications_refresh"](
                            hass, login.email, "other", "push"
                        )
                        await account["notifications_refresh_task"]
                    release.set()
                    await task
                    assert (
                        account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                        == "OFF"
                    )
                    with pytest.raises(HomeAssistantError, match="refresh"):
                        await services.enable_alarm(call(alarm_id="idx-1"))
                    send.assert_not_awaited()
                    reads.side_effect = None
                    await refresh_alarm_rows(
                        services,
                        login,
                        account,
                        reads,
                        [{**alarm, "version": "44", "status": "OFF"}],
                    )
                    assert (SERIAL, "idx-1") not in account["omitted_alarm_keys"]
                    return
                if delay == "old_id":
                    weekend["id"] = "new-alarm"
                    account["schedule_notifications_refresh"](
                        hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]

                    async def verify(*args):
                        release.set()
                        await task

                    services._verify_alarm.side_effect = verify
                    assert await services.update_alarm(
                        call(alarm_id="new-alarm", time=datetime.time(9))
                    )
                    await account["notifications_refresh_task"]
                    return
                if delay in ("timer_push", "reminder_push", "pending_timer_push"):
                    alarm["version"] = "42"
                    account["schedule_notifications_refresh"](
                        hass,
                        login.email,
                        SERIAL,
                        "PUSH_NOTIFICATION_CHANGE",
                        notification_type=(
                            "Timer" if delay == "timer_push" else "Reminder"
                        ),
                    )
                    release.set()
                    await asyncio.wait_for(asyncio.shield(task), timeout=2)
                    assert account["notifications"][SERIAL]["Alarm"]["idx-1"][
                        "status"
                    ] == ("ON" if delay == "pending_timer_push" else "OFF")
                    finish_worker.set()
                    await account["notifications_refresh_task"]
                    return
                if delay not in ("no_edit", "recovered"):
                    await services.update_alarm(
                        call(
                            alarm_id=alarm["id"],
                            time=datetime.time(8, 30),
                            days=["sat", "sun"],
                        )
                    )
                    if delay in ("worker", "same", "removed", "push"):
                        if delay == "push":
                            schedule(
                                hass,
                                login.email,
                                SERIAL,
                                "PUSH_NOTIFICATION_CHANGE",
                                login.url,
                            )
                        release.set()
                        await asyncio.wait_for(asyncio.shield(task), timeout=2)
                        assert (
                            account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
                        )
                        device = account["notifications"].get(serial, {})
                        if delay in ("removed", "push"):
                            assert not device.get("Timer")
                            assert not device.get("Reminder")
                        else:
                            assert device.get("Timer", {}).get("t1") == timer
                            assert device.get("Reminder", {}).get("r1") == reminder
                            assert device["timer_timestamp"]
                            client = MagicMock(
                                unique_id=serial,
                                device_serial_number=serial,
                                assumed_state=False,
                                _login=login,
                            )
                            sensor = TimerSensor(client, {}, login.email)
                            sensor.hass = hass
                            sensor.entity_id = "sensor.other_timer"
                            sensor._attr_name = "Other timer"
                            with (
                                patch.object(sensor, "schedule_update_ha_state"),
                                patch(
                                    "custom_components.alexa_media.sensor.async_track_point_in_utc_time"
                                ) as track,
                            ):
                                await sensor.async_update()
                            _, trigger, when = track.call_args.args
                            assert is_callback(trigger)
                            assert when == device["timer_timestamp"].replace(
                                microsecond=0
                            ) + datetime.timedelta(seconds=30)
                            trigger(when)
                            assert (
                                hass.bus.async_fire.call_args.kwargs["event_data"][
                                    "event"
                                ][0]
                                == "t1"
                            )
                    finish_worker.set()
                    await account["notifications_refresh_task"]
            finally:
                release.set()
                finish_worker.set()
                await task
            if delay == "response":
                assert "other" not in account["notifications"]
            if delay == "settling":
                assert not account.get("last_notif_poll")
            if delay == "omission":
                return [None, {**alarm, "id": "sibling", "deviceSerialNumber": "other"}]
            if delay == "failed_worker":
                assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
                assert SERIAL in account["notifications_pending"]
                return
            if delay in ("no_edit", "recovered"):
                assert not account["notifications_pending"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["originalTime"]
                    == "06:45:00.000"
                )
                assert reads.await_count == 1
                return
            assert reads.await_count == (1 if delay == "settling" else 2)
            await services.update_alarm(
                call(alarm_id=alarm["id"], time=datetime.time(9))
            )
            await account["notifications_refresh_task"]
            assert send.await_args.args[3]["trigger"]["recurrence"]["byDay"] == [
                "SA",
                "SU",
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "OFF"},
        {"recurringPattern": "XXXX-WE"},
        {"sound": {"id": "other"}},
        {"deviceSerialNumber": "other"},
    ],
)
async def test_external_disable_before_edit(changes):
    """Reject a changed or missing alarm before writing."""
    services, _, _ = services_with_timezone(RECURRING_ALARM)
    del services._verify_alarm
    with (
        patch.object(
            AlexaAPI,
            "get_notifications",
            return_value=[{**RECURRING_ALARM, **changes}],
        ),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(HomeAssistantError, match="changed"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("push", [True, False])
async def test_unverified_alarm(push):
    """Reject throttled reads and a push arriving during the preflight read."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    del services._verify_alarm

    async def fetch(_login):
        if push:
            get_account(services.hass, login.email)["notifications_pending"].add(SERIAL)
            return [RECURRING_ALARM.copy()]
        return None

    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=fetch),
        patch("asyncio.sleep", new=AsyncMock()),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(HomeAssistantError, match="refresh" if push else "verify"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_independent_echo_writes():
    """An edit on another Echo must not block an authorized toggle."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email)
    account["notifications"]["other"] = {
        "Alarm": {"idx-1": dict(RECURRING_ALARM, deviceSerialNumber="other")}
    }
    services._resolve_device.side_effect = lambda entity: (
        login,
        SERIAL if entity == ENTITY_ID else "other",
        DEVICE_TYPE,
    )

    async def write(*args):
        req = call(alarm_id="idx-1")
        req.data["entity_id"] = "media_player.other"
        return await services.disable_alarm(req)

    with (
        patch.object(AlexaAPI, "update_alarm", side_effect=write),
        patch.object(AlexaAPI, "disable_alarm", return_value=True) as disable,
    ):
        assert await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30))
        )
    disable.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enable_alarm", "disable_alarm", "update_alarm"])
async def test_alarm_write_resolves_device_once(operation):
    """Keep the write on the same authorized device throughout."""
    services, _, _ = services_with_timezone(RECURRING_ALARM)
    with patch.object(AlexaAPI, operation, return_value=True):
        assert await getattr(services, operation)(
            call(alarm_id=RECURRING_ALARM["id"], time=datetime.time(8, 30))
        )
    services._resolve_device.assert_called_once_with(ENTITY_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", ["/invalid", 123])
async def test_malformed_timezone_blocks_enable(zone):
    """Malformed device preferences must not enable an alarm in HA local time."""
    services, login, _ = services_with_timezone(ALARM)
    get_account(services.hass, login.email)["devices"]["media_player"][SERIAL] = {
        "timeZoneId": zone
    }
    with (
        patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        pytest.raises(ServiceValidationError, match="timezone"),
    ):
        await services.enable_alarm(call(alarm_id=ALARM["id"]))
    enable.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["ON", "OFF"])
@pytest.mark.parametrize("edit_first", [False, True])
async def test_overlapping_alarm_writes(initial, edit_first):
    """Reject competing changes even when callers use different ID formats."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": initial})
    started, release = asyncio.Event(), asyncio.Event()

    async def write(*args):
        if started.is_set():
            return True
        started.set()
        await release.wait()
        return True

    def edit():
        return services.update_alarm(
            call(alarm_id=ALARM["id"], time=datetime.time(8, 30))
        )

    def toggle():
        handler = services.enable_alarm if initial == "OFF" else services.disable_alarm
        return handler(call(alarm_id="idx-1"))

    first, second = (edit, toggle) if edit_first else (toggle, edit)
    with (
        patch.object(AlexaAPI, "update_alarm", side_effect=write),
        patch.object(AlexaAPI, "enable_alarm", side_effect=write),
        patch.object(AlexaAPI, "disable_alarm", side_effect=write),
    ):
        task = asyncio.create_task(first())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            if edit_first and initial == "ON":
                assert await asyncio.wait_for(second(), timeout=0.25)
            else:
                with pytest.raises(HomeAssistantError, match="in progress"):
                    await asyncio.wait_for(second(), timeout=0.25)
        finally:
            release.set()
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_restoration_refresh_barrier(lost):
    """Never publish temporary ON, even on a push and two lost cancel replies."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["status"] = "OFF"
        account["devices"]["media_player"][SERIAL] = {"timeZoneId": "UTC"}
        schedule = account["schedule_notifications_refresh"]

        def enqueue(hass, email, device_serial, reason, url, **kwargs):
            schedule(hass, email, device_serial, reason, **kwargs)

        services._functions["schedule_notifications_refresh"] = enqueue
        seen = []
        restored = False

        async def fetch(_login):
            seen.append(restored)
            return None if restored else [{**alarm, "status": "ON"}]

        async def restore(*args):
            nonlocal restored
            schedule(services.hass, login.email, SERIAL, "push")
            await asyncio.sleep(0)
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            if lost:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", side_effect=restore) as cancel,
        ):
            request = call(alarm_id=alarm["id"], time=datetime.time(8, 30))
            if lost:
                with pytest.raises(HomeAssistantError, match="may be enabled"):
                    await services.update_alarm(request)
            else:
                assert await services.update_alarm(request)
            restored = True
            worker = account.get("notifications_refresh_task")
            if worker:
                await worker
            assert cancel.await_count == (2 if lost else 1)
            assert any(seen)
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            assert SERIAL in account["notifications_pending"]
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.update_alarm(request)
            await account["notifications_refresh_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enable_alarm", "disable_alarm"])
async def test_uncertain_toggle_requests_refresh(operation):
    """A subsequent edit must not reuse status after a lost toggle response."""
    services, _, refresh = services_with_timezone(ALARM)
    with (
        patch.object(AlexaAPI, operation, side_effect=AlexapyConnectionError),
        pytest.raises(HomeAssistantError),
    ):
        await getattr(services, operation)(call(alarm_id=ALARM["id"]))
    assert refresh.call_args.kwargs["reason"] == operation


@pytest.mark.asyncio
async def test_uncertain_restoration_queues_refresh():
    """Reconcile even when no push arrives after a failed cancellation."""
    services, _, refresh = services_with_timezone(ALARM)
    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True),
        patch.object(AlexaAPI, "disable_alarm", side_effect=AlexapyConnectionError),
        pytest.raises(HomeAssistantError, match="may be enabled"),
    ):
        await services.update_alarm(
            call(alarm_id=ALARM["id"], time=datetime.time(8, 30))
        )
    assert refresh.call_args.kwargs["reason"] == "update_alarm_restore_disabled"


@pytest.mark.asyncio
async def test_pending_refresh_blocks_stale_edit():
    """A throttled refresh must not let a temporary ON become permanent."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email)
    account["notifications_pending"].add(SERIAL)
    schedule = account["schedule_notifications_refresh"] = MagicMock()
    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(HomeAssistantError, match="refresh"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_called()
    schedule.assert_called_once_with(
        services.hass, login.email, SERIAL, "update_alarm_retry"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "disconnect", "cancel"])
async def test_uncertain_active_edit_requires_refresh(failure):
    """A lost response must not let a time-only edit undo a weekend change."""
    alarm = {
        **RECURRING_ALARM,
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001",
        "provider": None,
    }
    services, login, refresh = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)
    await services.register()
    handler, schema = next(
        (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
        if args[1] == "update_alarm"
    )

    def edit(**kwargs):
        request = call(alarm_id=alarm["id"], time="08:30:00", **kwargs)
        request.data = schema(request.data)
        return handler(request)

    def schedule(hass, email, device_serial, reason, url, **kwargs):
        account["notifications_pending"].add(device_serial)

    refresh.side_effect = schedule
    remote = alarm.copy()

    async def transport(method, session, path, payload):
        days = payload["trigger"]["recurrence"]["byDay"]
        remote.update(rRuleData={"byWeekDays": days})
        if send.await_count == 1:
            if failure == "timeout":
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
            if failure == "disconnect":
                raise AlexapyConnectionError("lost response")
            raise asyncio.CancelledError
        return MagicMock(status=204)

    with patch.object(AlexaAPI, "_alarm_request", side_effect=transport) as send:
        with pytest.raises(
            asyncio.CancelledError if failure == "cancel" else HomeAssistantError
        ):
            await edit(days=["sat", "sun"])
        assert remote["rRuleData"]["byWeekDays"] == ["SA", "SU"]
        with pytest.raises(HomeAssistantError, match="refresh"):
            await edit()
        assert send.await_count == 1
        refresh.assert_called_once_with(
            services.hass,
            login.email,
            device_serial=SERIAL,
            reason="update_alarm",
            alarm_index="idx-1",
            url=login.url,
        )
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = remote.copy()
        account["notifications_pending"].clear()
        # Simulate the confirmed refresh. The real worker is covered below.
        account["unsettled_edits"].clear()
        assert await edit()
        assert remote["rRuleData"]["byWeekDays"] == ["SA", "SU"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_real_cooldown(changed):
    """Use AlexaPy's actual ten-second per-account throttle after a refresh."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    del services._verify_alarm
    login.session.closed = False
    now = 1000.0
    alarm = {k: v for k, v in RECURRING_ALARM.items() if k != "date_time"}
    response = MagicMock(status=200)
    response.text = AsyncMock(
        side_effect=[
            json.dumps({"notifications": [alarm]}),
            json.dumps(
                {"notifications": [{**alarm, "status": "OFF" if changed else "ON"}]}
            ),
        ]
    )

    async def advance(seconds):
        nonlocal now
        now += seconds

    with (
        patch.object(AlexaAPI, "_notif_last_call", {}, create=True),
        patch.object(
            AlexaAPI, "_get_alexa_api_base", return_value="https://alexa.example.com"
        ),
        patch(
            "alexapy.alexaapi.send_request", new=AsyncMock(return_value=response)
        ) as send,
        patch("time.time", side_effect=lambda: now),
        patch("asyncio.sleep", side_effect=advance) as wait,
        patch.object(AlexaAPI, "update_alarm", return_value=True) as write,
    ):
        assert await AlexaAPI.get_notifications(login)
        request = call(alarm_id="idx-1", time=datetime.time(8, 30))
        if changed:
            with pytest.raises(HomeAssistantError, match="changed"):
                await services.update_alarm(request)
            write.assert_not_awaited()
        else:
            assert await services.update_alarm(request)
        wait.assert_awaited_once_with(10)
        assert send.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [SERIAL, "other"])
async def test_publish_unrelated_disable(other):
    """Publish a second cancellation while the edited alarm is temporarily ON."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["status"] = "OFF"
        second = {
            **RECURRING_ALARM,
            "deviceSerialNumber": other,
            "notificationIndex": "idx-2",
            "id": "second",
        }
        account["notifications"].setdefault(other, {"Alarm": {}})["Alarm"][
            "idx-2"
        ] = second
        services._resolve_device.side_effect = lambda entity: (
            login,
            SERIAL if entity == ENTITY_ID else other,
            DEVICE_TYPE,
        )
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )

        held = asyncio.Event()
        reading = asyncio.Event()

        async def fetch(*args):
            if not reading.is_set():
                reading.set()
                await held.wait()
                return [{**alarm, "status": "ON"}, {**second, "status": "OFF"}]
            return [alarm.copy(), {**second, "status": "OFF"}]

        async def edit(*args):
            req = call(alarm_id="idx-2")
            req.data["entity_id"] = "media_player.other"
            try:
                assert await services.disable_alarm(req)
                await asyncio.wait_for(reading.wait(), timeout=1)
                assert listener.call_args.args[2]["alarm_changed"] == (other, "idx-2")
                assert (
                    account["notifications"][other]["Alarm"]["idx-2"]["status"] == "OFF"
                )
            finally:
                held.set()
            await asyncio.wait_for(
                asyncio.shield(account["notifications_refresh_task"]), timeout=0.5
            )
            assert account["notifications"][other]["Alarm"]["idx-2"]["status"] == "OFF"
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            return True

        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=fetch,
            ),
            patch(
                "custom_components.alexa_media.services.async_dispatcher_send"
            ) as listener,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            try:
                assert await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            finally:
                held.set()
                if worker := account.get("notifications_refresh_task"):
                    await worker


@pytest.mark.asyncio
async def test_late_restore():
    """A late acknowledgement must not be reported as a timely cancellation."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    now = NOW.replace(tzinfo=datetime.UTC)

    async def cancel(*args):
        clock.return_value = now + datetime.timedelta(seconds=302)
        return True

    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now", return_value=now
        ) as clock,
        patch.object(AlexaAPI, "update_alarm", return_value=True),
        patch.object(AlexaAPI, "disable_alarm", side_effect=cancel) as off,
        pytest.raises(HomeAssistantError, match="may have rung"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(7, 5, 1)))
    off.assert_awaited_once()


@pytest.mark.asyncio
async def test_disable_during_verification():
    """An acknowledged cancellation supersedes a pending edit immediately."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)

    async def verify(*args):
        assert await services.disable_alarm(call(alarm_id=ALARM["id"]))

    services._verify_alarm.side_effect = verify
    with (
        patch.object(AlexaAPI, "disable_alarm", return_value=True),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(HomeAssistantError, match="changed"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()
    assert (
        get_account(services.hass, login.email)["notifications"][SERIAL]["Alarm"][
            "idx-1"
        ]["status"]
        == "OFF"
    )


@pytest.mark.asyncio
async def test_enable_independent_alarm():
    """A different alarm on this Echo can be enabled before the edit refresh."""
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email)
    account["notifications"][SERIAL]["Alarm"]["idx-2"] = {
        **ALARM,
        "notificationIndex": "idx-2",
    }
    refresh.side_effect = lambda *a, **k: account["notifications_pending"].add(SERIAL)
    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True),
        patch.object(AlexaAPI, "enable_alarm", return_value=True),
    ):
        assert await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30))
        )
        assert await services.enable_alarm(call(alarm_id="idx-2"))
        with pytest.raises(HomeAssistantError, match="refresh"):
            await services.enable_alarm(call(alarm_id="idx-1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize("cached", [False, True, "replacement"])
async def test_delete_while_protected(status, cached):
    """An absent alarm must not be resurrected during a schedule edit."""
    async with notification_workers() as (services, login, account, alarm, _):

        alarm["status"] = status
        snapshots = []

        async def edit(*args):
            schedule = account["schedule_notifications_refresh"]
            assert await services.delete_alarm(call(alarm_id="idx-1"))
            schedule(services.hass, login.email, SERIAL, "delete_alarm")
            await account["notifications_refresh_task"]
            snapshots.append(account["notifications"])
            return True

        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=(
                    [{**alarm, "id": "new-id"}]
                    if cached == "replacement"
                    else [alarm.copy()] if cached else []
                ),
            ),
            patch.object(AlexaAPI, "delete_notification", return_value=True),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as disable,
            pytest.raises(HomeAssistantError, match="deleted"),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        disable.assert_not_awaited()
        assert len(snapshots) == 1
        if cached == "replacement":
            assert snapshots[0][SERIAL]["Alarm"]["idx-1"]["id"] == "new-id"
        else:
            assert SERIAL not in snapshots[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
async def test_shared_deadline(status):
    """Reserve time for OFF even when disable races an active edit."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": status})
    loop = asyncio.get_running_loop()
    start = loop.time()
    real_timeout_at = asyncio.timeout_at

    def expire(deadline):
        assert deadline - start == pytest.approx(180, abs=0.5)
        return real_timeout_at(loop.time())

    async def hang(*args):
        if status == "ON":
            assert await services.disable_alarm(call(alarm_id="idx-1"))
        await asyncio.Event().wait()

    with (
        patch("asyncio.timeout_at", side_effect=expire),
        patch("asyncio.sleep", new=AsyncMock()),
        patch.object(AlexaAPI, "update_alarm", side_effect=hang),
        patch.object(
            AlexaAPI,
            "disable_alarm",
            side_effect=([True] if status == "ON" else []) + [False, True],
        ) as cancel,
        pytest.raises(HomeAssistantError, match="timed out"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(7, 5, 1)))
    assert cancel.await_count == (3 if status == "ON" else 2)


@pytest.mark.asyncio
async def test_superseded_enable():
    """The switch must not optimistically show ON after compensation."""
    services, _, refresh = services_with_timezone(RECURRING_ALARM)

    async def enable(*args):
        assert await services.disable_alarm(call(alarm_id="idx-1"))
        return True

    with (
        patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
        pytest.raises(HomeAssistantError, match="superseded"),
    ):
        await services.enable_alarm(call(alarm_id="idx-1"))
    assert off.await_count == 2
    assert refresh.call_args.kwargs["reason"] == "update_alarm_restore_disabled"


@pytest.mark.asyncio
async def test_late_disable_ack():
    """A later snapshot survives a delayed acknowledgement of the old operation."""
    services, login, _ = services_with_timezone({**RECURRING_ALARM, "version": "41"})
    account = get_account(services.hass, login.email)
    newer = {**RECURRING_ALARM, "version": "42"}

    async def disable(*args):
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = newer
        return True

    with patch.object(AlexaAPI, "disable_alarm", side_effect=disable):
        assert await services.disable_alarm(call(alarm_id="idx-1"))
    assert account["notifications"][SERIAL]["Alarm"]["idx-1"] is newer


@pytest.mark.asyncio
async def test_disable_outlives_edit():
    """Keep the marker until an independent cancellation also settles."""
    services, _, _ = services_with_timezone(RECURRING_ALARM)
    started, release = asyncio.Event(), asyncio.Event()
    tasks = []

    async def disable(*args):
        if not started.is_set():
            started.set()
            await release.wait()
        return True

    async def edit(*args):
        tasks.append(
            asyncio.create_task(services.disable_alarm(call(alarm_id="idx-1")))
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        return True

    with (
        patch.object(AlexaAPI, "disable_alarm", side_effect=disable),
        patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        patch.object(AlexaAPI, "enable_alarm", return_value=True),
    ):
        try:
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            with pytest.raises(HomeAssistantError, match="in progress"):
                await services.enable_alarm(call(alarm_id="idx-1"))
        finally:
            release.set()
            await asyncio.gather(*tasks)
        with pytest.raises(HomeAssistantError, match="refresh"):
            await services.enable_alarm(call(alarm_id="idx-1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", ["other", "third"])
async def test_other_echo_cancellation_during_read(batch):
    """A superseded read can still disarm an unaffected Echo before a retry."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {**RECURRING_ALARM, "deviceSerialNumber": "other", "version": "42"}
        account["notifications"]["other"] = {"Alarm": {"idx-1": other}}
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                schedule(services.hass, login.email, SERIAL, "update_alarm")
                return [
                    {**alarm, "status": "OFF"},
                    {**other, "status": "OFF", "version": "43"},
                ]
            return None

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            schedule(services.hass, login.email, batch, "push")
            await account["notifications_refresh_task"]
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "ON"
        assert account["notifications"]["other"]["Alarm"]["idx-1"]["status"] == (
            "ON" if batch == "other" else "OFF"
        )
        assert SERIAL in account["notifications_pending"]


@pytest.mark.asyncio
async def test_refreshed_disable_ack():
    """An unchanged version survives a snapshot replacement while disabling."""
    alarm = {**RECURRING_ALARM, "version": "42"}
    services, login, _ = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)

    async def disable(*args):
        account["notifications"] = {SERIAL: {"Alarm": {"idx-1": alarm.copy()}}}
        return True

    with patch.object(AlexaAPI, "disable_alarm", side_effect=disable):
        assert await services.disable_alarm(call(alarm_id="idx-1"))
    assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [None, [], ["mon"]])
async def test_monthly_is_not_rewritten(days):
    """Do not silently replace P1M with a one-off or weekly rule."""
    services, _, _ = services_with_timezone(
        {**RECURRING_ALARM, "recurringPattern": "P1M"}
    )
    args = {} if days is None else {"days": days}
    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(ServiceValidationError, match="Monthly"),
    ):
        await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30), **args)
        )
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,prior,status",
    [
        ("43", "ON", "OFF"),
        ("44", "ON", "OFF"),
        ("43", "SNOOZED", "OFF"),
        ("43", "ON", "ON"),
    ],
)
async def test_partial_dismissal(version, prior, status):
    """Keep the one-off dismissal event and invalidate older reads exactly once."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {
            **RECURRING_ALARM,
            "deviceSerialNumber": "other",
            "recurringPattern": "XXXX-WD" if status == "ON" else None,
            "status": prior,
            "version": "42",
        }
        account["notifications"]["other"] = {"Alarm": {"idx-1": other}}
        before = account["notifications"]
        services.hass.bus.async_fire.reset_mock()
        del services._verify_alarm
        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[
                    alarm.copy(),
                    {**other, "status": status, "version": version},
                ],
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        assert services.hass.bus.async_fire.call_count == int(version == "43")
        if version == "43":
            assert_dismissal(services, "other", version)
        assert account["notifications"] is not before
        assert account["notifications"]["other"]["Alarm"]["idx-1"]["version"] == version


@pytest.mark.asyncio
async def test_worker_outdated_after_partial():
    """Reject the older worker snapshot and retry its batch."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {**RECURRING_ALARM, "deviceSerialNumber": "other"}
        account["notifications"]["other"] = {"Alarm": {"idx-1": other}}

        async def fetch(*args):
            if read.await_count == 1:
                account["publish_alarm_cancellations"](
                    [{**other, "status": "OFF"}], {SERIAL}
                )
                return [alarm.copy(), other.copy()]
            return None

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
        assert account["notifications"]["other"]["Alarm"]["idx-1"]["status"] == "OFF"
        assert SERIAL in account["notifications_pending"]


@pytest.mark.asyncio
async def test_compensating_ack():
    """A lost standalone response followed by confirmed compensation publishes OFF."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)

    async def cancel(*args):
        if off.await_count == 1:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        return True

    async def write(*args):
        with pytest.raises(HomeAssistantError):
            await services.disable_alarm(call(alarm_id="idx-1"))
        return True

    with (
        patch.object(AlexaAPI, "update_alarm", side_effect=write),
        patch.object(AlexaAPI, "disable_alarm", side_effect=cancel) as off,
    ):
        assert await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30))
        )
    assert (
        get_account(services.hass, login.email)["notifications"][SERIAL]["Alarm"][
            "idx-1"
        ]["status"]
        == "OFF"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, TimeoutError, AlexapyConnectionError, asyncio.CancelledError]
)
async def test_cached_schedule_does_not_rearm(failure):
    """Do not resend the previous schedule on enable after a cached read."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )
        alarm["version"] = "42"

        async def timeout(*args):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)

        fresh = {**alarm, "originalTime": "08:30:00.000"}
        with (
            patch.object(
                AlexaAPI,
                "update_alarm",
                return_value=True,
                side_effect=timeout if failure is TimeoutError else failure,
            ) as update,
            patch.object(
                AlexaAPI, "get_notifications", return_value=[{**alarm, "version": "43"}]
            ) as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            req = call(alarm_id="idx-1", time=datetime.time(8, 30))
            if failure:
                with pytest.raises(
                    asyncio.CancelledError
                    if failure is asyncio.CancelledError
                    else HomeAssistantError
                ):
                    await services.update_alarm(req)
            else:
                assert await services.update_alarm(req)
            await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.update_alarm(req)
            assert update.await_count == 1
            # A requested time with a regressed version cannot confirm an edit.
            read.return_value = [fresh]
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert (SERIAL, "idx-1") in account["unsettled_edits"]
            read.return_value = [{**fresh, "version": "45"}]
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]
            assert "08:30:00" in enable.await_args.args[2]


@pytest.mark.asyncio
async def test_compensation_uses_current_version():
    """Capture the record at cancellation time after a superseded enable."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email)

    async def enable(*args):
        assert await services.disable_alarm(call(alarm_id="idx-1"))
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = {
            **RECURRING_ALARM,
            "version": "42",
        }
        return True

    with (
        patch.object(AlexaAPI, "disable_alarm", return_value=True),
        patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
        pytest.raises(HomeAssistantError, match="superseded"),
    ):
        await services.enable_alarm(call(alarm_id="idx-1"))
    assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
async def test_partial_deletion():
    """Only a current read can confirm deletion on another Echo."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {**RECURRING_ALARM, "deviceSerialNumber": "other"}
        account["notifications"]["other"] = {"Alarm": {"idx-1": other}}
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                schedule(services.hass, login.email, SERIAL, "update_alarm")
                return [alarm.copy()]
            return None

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(integration, "async_dispatcher_send") as send,
        ):
            schedule(services.hass, login.email, "other", "push")
            await account["notifications_refresh_task"]
        assert account["notifications"]["other"]["Alarm"]["idx-1"] == other
        assert not any(
            "notifications_refreshed" in c.args[2] for c in send.call_args_list
        )
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[alarm.copy()]),
            patch.object(integration, "async_dispatcher_send") as completed,
        ):
            schedule(services.hass, login.email, "other", "push")
            await account["notifications_refresh_task"]
            assert any(
                "notifications_refreshed" in c.args[2] for c in completed.call_args_list
            )
        assert not account["notifications"].get("other", {}).get("Alarm")
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"] == alarm["id"]


@pytest.mark.asyncio
async def test_rejected_alarm_retry():
    """Only a definitive refusal releases the target before an unchanged read."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )
        req = call(alarm_id="idx-1", time=datetime.time(8, 30))
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[alarm.copy()]),
            patch.object(
                AlexaAPI,
                "update_alarm",
                side_effect=[AlexapyTooManyRequestsError, True],
            ),
            patch.object(AlexaAPI, "enable_alarm", return_value=True),
        ):
            with pytest.raises(HomeAssistantError):
                await services.update_alarm(req)
            await account["notifications_refresh_task"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]
            assert await services.update_alarm(req)
            await account["notifications_refresh_task"]


@pytest.mark.asyncio
async def test_push_on_last_attempt():
    """An arrival during the last read gets a fresh bounded worker."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                schedule(services.hass, login.email, SERIAL, "push")
                return None
            return [alarm.copy()]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(integration, "NOTIFY_REFRESH_MAX_RETRIES", 0),
            patch.object(integration, "asyncio", wraps=asyncio) as clock,
        ):
            clock.sleep = AsyncMock()
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            if worker := account.get("notifications_refresh_task"):
                await worker
            assert read.await_count == 2
            assert not account["notifications_pending"]
            clock.sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
async def test_dismissal_during_edit(status):
    """Publish the recurring dismissal once while the edited record is protected."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        if status == "OFF":
            alarm.update(recurringPattern=None, rRuleData=None)
        schedule = account["schedule_notifications_refresh"]
        services.hass.bus.async_fire.reset_mock()

        async def edit(*args):
            for _ in range(2):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
            assert services.hass.bus.async_fire.call_count == 1
            assert_dismissal(services, SERIAL, "43")
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == status
            )
            return True

        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[{**alarm, "version": "43", "status": status}],
            ),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert services.hass.bus.async_fire.call_count == 1
            assert_dismissal(services, SERIAL, "43")


def test_update_alarm_locales():
    """Every locale with alarm creation must also describe editing."""
    base = Path(integration.__file__).parent
    for path in (base / "translations").glob("*.json"):
        services = json.loads(path.read_text(encoding="utf-8"))["services"]
        if "create_alarm" in services:
            action = services["update_alarm"]
            fields = action["fields"]
            assert set(fields) == {"entity_id", "alarm_id", "time", "days"}, path
            for item in (action, *fields.values()):
                assert item["name"].strip() and item["description"].strip(), path


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", [None, "America/New_York"])
async def test_timezone_after_read(zone):
    """Do not write using a stale timezone after a preflight delay."""
    services, login, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})

    async def verify(*args):
        get_account(services.hass, login.email)["devices"]["media_player"][SERIAL][
            "timeZoneId"
        ] = zone

    services._verify_alarm.side_effect = verify
    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        patch.object(AlexaAPI, "disable_alarm", return_value=True),
        pytest.raises(ServiceValidationError, match="timezone"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        AlexapyConnectionError,
        asyncio.CancelledError,
        AlexapyLoginError,
        ClientResponseError(MagicMock(), ()),
        ClientPayloadError("lost"),
        "timeout",
    ],
)
@pytest.mark.parametrize("late", [False, True])
async def test_refused_edit_recovery(failure, late):
    """AlexaPy collapses HTTP 400 and 5xx to a False result."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )
        req = call(alarm_id="idx-1", time=datetime.time(8, 30))
        login.test_loggedin = AsyncMock(return_value=True)

        async def send(*args):
            if put.await_count > 1:
                return MagicMock(status=204)
            if failure == "timeout":
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
            if failure:
                raise failure
            return None

        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[alarm.copy()]),
            patch.object(AlexaAPI, "_alarm_request", side_effect=send) as put,
            patch.object(AlexaAPI, "enable_alarm", return_value=True),
            patch(
                "custom_components.alexa_media.services.monotonic",
                create=True,
                return_value=1000,
            ) as clock,
        ):
            with pytest.raises(
                asyncio.CancelledError
                if failure is asyncio.CancelledError
                else HomeAssistantError
            ):
                await services.update_alarm(req)
            if late:
                clock.return_value += 61
            await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]
            if not late:
                clock.return_value += 61
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]
            assert await services.update_alarm(req)
            await account["notifications_refresh_task"]


def assert_dismissal(services, serial, version):
    """Verify the exact event delivered to automations."""
    fired = services.hass.bus.async_fire.call_args
    assert fired.args == ("alexa_media_alarm_dismissal_event",)
    data = fired.kwargs["event_data"]
    assert data["device"] == {"id": serial}
    assert data["event"]["notificationIndex"] == "idx-1"
    assert data["event"]["version"] == version


@pytest.mark.asyncio
async def test_dismissal_during_disable():
    """An immediate OFF must preserve the baseline for one dismissal event."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        schedule = account["schedule_notifications_refresh"]
        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[{**alarm, "status": "OFF", "version": "43"}],
            ),
        ):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            for _ in range(2):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
            assert services.hass.bus.async_fire.call_count == 1
            assert_dismissal(services, SERIAL, "43")


@pytest.mark.asyncio
async def test_partial_schedule_confirmation():
    """A partial record with the requested time also releases both markers."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        with patch.object(AlexaAPI, "update_alarm", return_value=True):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        account["publish_alarm_cancellations"](
            [
                {
                    **alarm,
                    "status": "OFF",
                    "version": "44",
                    "originalTime": "08:30:00.000",
                }
            ],
            set(),
        )
        assert not account["unsettled_edits"]
        assert not account["expected_alarm_schedules"]


@pytest.mark.asyncio
@pytest.mark.parametrize("other_serial", [SERIAL, "other"])
async def test_two_echo_cancellations(other_serial):
    """Publish unrelated changes immediately but reread the detached batch."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {
            **RECURRING_ALARM,
            "deviceSerialNumber": other_serial,
            "notificationIndex": "idx-2",
            "id": "second",
        }
        account["notifications"].setdefault(other_serial, {"Alarm": {}})["Alarm"][
            "idx-2"
        ] = other
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                assert await services.disable_alarm(call(alarm_id="idx-1"))
                return [alarm.copy(), {**other, "status": "OFF"}]
            assert account["notifications"][other_serial]["Alarm"]["idx-2"][
                "status"
            ] == ("ON" if other_serial == "other" else "OFF")
            return [{**alarm, "status": "OFF"}, {**other, "status": "OFF"}]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            schedule(services.hass, login.email, "other", "push")
            await account["notifications_refresh_task"]
        assert read.await_count == 2
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
        assert (
            account["notifications"][other_serial]["Alarm"]["idx-2"]["status"] == "OFF"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", ["ON", "OFF"])
async def test_protected_disable_dismissal(observed):
    """An unchanged intermediate read must not consume the dismissal baseline."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        schedule = account["schedule_notifications_refresh"]

        async def edit(*args):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            for _ in range(2):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
            assert_dismissal(services, SERIAL, "43")
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            return True

        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [alarm.copy()],
                    [{**alarm, "status": observed, "version": "43"}],
                ],
            ),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            assert services.hass.bus.async_fire.call_count == 1


@pytest.mark.asyncio
async def test_schedule_reverted_after_ack():
    """Require repeated evidence after the longer acknowledgement grace period."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "get_notifications", return_value=[alarm.copy()]),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "enable_alarm", return_value=True),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            clock.return_value += 301
            await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            await account["notifications_refresh_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reload", "payload"])
async def test_interrupted_preflight(failure):
    """Stop before PUT when the read is truncated or the entry has reloaded."""
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    del services._verify_alarm

    async def fetch(*args):
        if failure == "payload":
            raise ClientPayloadError("truncated")
        get_account(services.hass, login.email)["alarm_writes"] = {
            (SERIAL, "idx-1"): {"cancel": False, "active": 1}
        }
        return [RECURRING_ALARM.copy()]

    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=fetch),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        pytest.raises(
            HomeAssistantError, match="verify" if failure == "payload" else "retry"
        ),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["OFF", "ON"])
@pytest.mark.parametrize("old_first", [False, True])
async def test_cached_intermediate_on(later, old_first):
    """Do not rearm the sensor from the PUT snapshot after confirmed restoration."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["status"] = "OFF"
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, device_serial, reason, url, **kwargs: schedule(
                hass, email, device_serial, reason, **kwargs
            )
        )
        active = {
            **alarm,
            "status": "ON",
            "originalTime": "08:30:00.000",
            "version": "43",
        }
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[alarm.copy() if old_first else active.copy()],
            ) as read,
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            await account["notifications_refresh_task"]
            if old_first:
                read.return_value = [active.copy()]
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            assert (SERIAL, "idx-1") in account["unsettled_edits"]
            clock.return_value += 61
            read.return_value = [{**active, "status": later, "version": "45"}]
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == later
            assert not account["unsettled_edits"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [True, False])
async def test_restore_survives_interruption(interrupt):
    """Keep the write lock until OFF completes even if the script stops."""
    services, login, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    entered = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()

    async def restore(*args):
        if not interrupt and disable.await_count == 1:
            raise ClientResponseError(MagicMock(), ())
        entered.set()
        await release.wait()
        completed.set()
        return True

    with (
        patch.object(AlexaAPI, "update_alarm", return_value=True),
        patch.object(AlexaAPI, "disable_alarm", side_effect=restore) as disable,
    ):
        task = asyncio.create_task(
            services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
        )
        try:
            if interrupt:
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                assert get_account(services.hass, login.email)["alarm_writes"]
        finally:
            release.set()
            if interrupt:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await task
        assert completed.is_set()
        assert disable.await_count == (1 if interrupt else 2)


@pytest.mark.asyncio
async def test_verify_same_echo_other_alarm():
    """A read for A can also deliver B's cancellation on the same Echo."""
    async with notification_workers() as (services, login, account, alarm, _):
        other = {**alarm, "notificationIndex": "idx-2", "id": "other", "version": "42"}
        account["notifications"][SERIAL]["Alarm"]["idx-2"] = other
        del services._verify_alarm
        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[
                    alarm.copy(),
                    {**other, "status": "OFF", "version": "43"},
                ],
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        assert account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["41", "42"])
async def test_pre_disable_read(version):
    """Stale data cannot rearm a callback or consume a dismissal."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        schedule = account["schedule_notifications_refresh"]
        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [{**alarm, "version": version}],
                    [{**alarm, "status": "OFF", "version": "43"}],
                ],
            ),
        ):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            services.hass.bus.async_fire.assert_not_called()
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert_dismissal(services, SERIAL, "43")


@pytest.mark.asyncio
async def test_invalid_prior_schedule():
    """Reject malformed cloud data without blocking future edits."""
    services, login, _ = services_with_timezone(
        {**RECURRING_ALARM, "rRuleData": {"byWeekDays": 1}}
    )
    with (
        patch.object(AlexaAPI, "update_alarm") as update,
        pytest.raises(ServiceValidationError),
    ):
        await services.update_alarm(
            call(alarm_id="idx-1", time=datetime.time(8, 30), days=["mon"])
        )
    update.assert_not_awaited()
    assert not get_account(services.hass, login.email).get("unsettled_edits")


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_target_preflight_off(invalid):
    """Propagate a confirmed cancellation before refusing the edit."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        del services._verify_alarm
        records = [{**alarm, "version": "44", "status": "OFF"}]
        if invalid:
            records.insert(0, None)
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=records),
            patch.object(AlexaAPI, "update_alarm") as put,
            pytest.raises(HomeAssistantError, match="changed"),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        put.assert_not_awaited()
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
async def test_missing_during_put():
    """Only remove an omitted alarm after its edit completes."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]

        async def edit(*args):
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[]),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        ):
            with pytest.raises(HomeAssistantError, match="missing.*Alexa app"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert SERIAL not in account["notifications"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["older", "malformed", "clock"])
async def test_rejected_read_not_confirmation(bad):
    """An old record cannot confirm a synthetic OFF or settle the edit."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        schedule = account["schedule_notifications_refresh"]
        active = {
            **alarm,
            "version": "44",
            "status": "ON",
            "originalTime": "08:30:00.000",
        }
        rejected = (
            {**alarm, "version": "41"}
            if bad == "older"
            else {
                **alarm,
                "version": "45",
                "originalTime": "99:89" if bad == "clock" else 123,
            }
        )
        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [active],
                    [rejected],
                    [{**active, "status": "OFF", "version": "46"}],
                ],
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            for pending in (True, True, False):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
                assert bool(account["unsettled_edits"]) is pending
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["originalTime"]
                    == "08:30:00.000"
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"type": "Alarm", "deviceSerialNumber": SERIAL},
        {**RECURRING_ALARM, "notificationIndex": 5},
    ],
)
async def test_incomplete_cloud_snapshot(bad):
    """Invalid rows do not mean the last alarm disappeared."""
    async with notification_workers() as (services, login, account, alarm, _):
        schedule = account["schedule_notifications_refresh"]
        with patch.object(AlexaAPI, "get_notifications", return_value=[bad]):
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
            assert SERIAL in account["notifications_pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["42", None])
async def test_stale_after_enable_compensation(prior):
    """The superseded enable can still appear in the next cloud snapshot."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(status="OFF", version=prior)

        async def enable(*args):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            return True

        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [{**alarm, "version": "43"}],
                    [{**alarm, "status": "ON", "version": "44"}],
                    [{**alarm, "version": "46"}],
                    [{**alarm, "version": "46"}],
                ],
            ),
        ):
            with pytest.raises(HomeAssistantError, match="superseded"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            for pending in (True, True, False):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                    == "OFF"
                )
                assert bool(account["unsettled_edits"]) is pending
            if prior is None:
                clock.return_value += 61
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert not account["unsettled_edits"]


def test_local_time_schema():
    """Only accept local clock readings."""
    data = call(alarm_id="idx-1", time="08:30").data
    for value in ("08:30", datetime.time(8, 30)):
        assert UPDATE_ALARM_SCHEMA({**data, "time": value})["time"] == datetime.time(
            8, 30
        )
    with pytest.raises(vol.Invalid):
        UPDATE_ALARM_SCHEMA({**data, "time": datetime.time(8, 30, tzinfo=datetime.UTC)})


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["enable_alarm", "disable_alarm"])
async def test_unknown_toggle_result(method):
    services, _, refresh = services_with_timezone(ALARM)
    with (
        patch.object(AlexaAPI, method, return_value=False),
        pytest.raises(HomeAssistantError),
    ):
        await getattr(services, method)(call(alarm_id=ALARM["id"]))
    assert refresh.call_args.kwargs["reason"] == method


@pytest.mark.asyncio
@pytest.mark.parametrize("disable", [False, True])
async def test_read_between_edit_and_confirmation(disable):
    """Neither alternate clock spelling nor a cached activation settles an edit."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="41", originalTime="06:30:00.000")
        schedule = account["schedule_notifications_refresh"]
        with (
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [
                        {
                            **alarm,
                            "version": "43",
                            "originalTime": "08:30" if disable else "06:30",
                        }
                    ],
                    [
                        {
                            **alarm,
                            "version": "45",
                            "originalTime": "08:30:00.000",
                            "status": "OFF" if disable else "ON",
                        }
                    ],
                ],
            ),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if disable:
                await services.disable_alarm(call(alarm_id="idx-1"))
            for pending in (True, False):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
                if disable:
                    assert (
                        account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                        == "OFF"
                    )
                assert bool(account["unsettled_edits"]) is pending


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
async def test_legacy_alarm_notification(partial):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "41"
        legacy = {
            **alarm,
            "status": "OFF",
            "version": "43",
            "originalTime": None,
            "alarmTime": 1792564200000,
        }
        if partial:
            account["publish_alarm_cancellations"](
                [
                    {**legacy, "notificationIndex": []},
                    {**legacy, "deviceSerialNumber": {}, "notificationIndex": "idx"},
                    legacy,
                ],
                set(),
            )
        else:
            with patch.object(AlexaAPI, "get_notifications", return_value=[legacy]):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_delete_while_restoring(confirmed):
    """Retry only while deletion remains unconfirmed."""
    services, _, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})

    async def cancel(*args):
        if off.await_count == 1:
            try:
                await services.delete_alarm(call(alarm_id="idx-1"))
            except HomeAssistantError:
                assert not confirmed
            return False
        return True

    with (
        patch.object(AlexaAPI, "delete_notification", return_value=confirmed),
        patch.object(AlexaAPI, "disable_alarm", side_effect=cancel) as off,
        patch.object(AlexaAPI, "update_alarm", return_value=True),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        req = call(alarm_id="idx-1", time=datetime.time(8, 30))
        if confirmed:
            with pytest.raises(HomeAssistantError, match="deleted"):
                await services.update_alarm(req)
        else:
            assert await services.update_alarm(req)
        assert off.await_count == (1 if confirmed else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_delete_starts_first(confirmed):
    services, login, _ = services_with_timezone(RECURRING_ALARM)

    async def delete(*args):
        with pytest.raises(HomeAssistantError, match="progress"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        with pytest.raises(HomeAssistantError, match="progress"):
            await services.enable_alarm(call(alarm_id="idx-1"))
        return confirmed

    with (
        patch.object(AlexaAPI, "delete_notification", side_effect=delete),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
    ):
        if confirmed:
            assert await services.delete_alarm(call(alarm_id="idx-1"))
        else:
            with pytest.raises(HomeAssistantError, match="refused"):
                await services.delete_alarm(call(alarm_id="idx-1"))
        update.assert_not_awaited()
        enable.assert_not_awaited()
        assert not get_account(services.hass, login.email).get("alarm_writes")


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("missing", ["originalDate", "originalTime"])
async def test_incomplete_cancellation(partial, missing):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "41"
        off = {
            **alarm,
            "version": "43",
            "status": "OFF",
            missing: None,
            "alarmTime": None,
        }
        if partial:
            account["publish_alarm_cancellations"]([off], set())
        else:
            with patch.object(AlexaAPI, "get_notifications", return_value=[off]):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
        updated = account["notifications"][SERIAL]["Alarm"]["idx-1"]
        assert updated["status"] == "OFF"
        assert updated[missing] == alarm[missing]
        assert updated["date_time"]


@pytest.mark.asyncio
async def test_version_overflow():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "41"
        account["publish_alarm_cancellations"](
            [
                {**alarm, "version": float("inf"), "status": "OFF"},
                {**alarm, "version": "42", "status": "OFF"},
            ],
            set(),
        )
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


def test_whole_second_schedule():
    value = NOW.time().replace(microsecond=999999)
    with pytest.raises(ServiceValidationError):
        integration.services.resolve_alarm_schedule(value, ["today"], datetime.UTC)
    assert (
        integration.services.next_alarm_time(value, [], time_zone=datetime.UTC)[:10]
        == (NOW.date() + datetime.timedelta(days=1)).isoformat()
    )


@pytest.mark.asyncio
async def test_legacy_recurrence_local_weekday():
    """A Sunday 23:30 local alarm is already Monday in UTC."""
    from custom_components.alexa_media.sensor import AlarmSensor

    zone = ZoneInfo("America/New_York")
    sunday = datetime.datetime(2026, 12, 13, 23, 30, tzinfo=zone)
    async with notification_workers() as (services, login, account, alarm, _):
        legacy = {
            **alarm,
            "originalTime": None,
            "alarmTime": int(sunday.timestamp() * 1000),
            "rRuleData": {"byWeekDays": ["MO"]},
        }
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[legacy]),
            patch.object(integration.dt, "DEFAULT_TIME_ZONE", zone),
            patch.object(
                integration.dt, "now", return_value=sunday + datetime.timedelta(hours=3)
            ),
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            record = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            sensor = MagicMock(_sensor_property="date_time", _debug=False)
            AlarmSensor._update_recurring_alarm(sensor, ("idx-1", record))
            assert record["date_time"] == sunday + datetime.timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("edited", [False, True])
async def test_repeated_dismissal_after_disable(partial, edited):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        event = {**alarm, "status": "ON", "version": "43"}
        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "get_notifications", return_value=[event]) as read,
        ):
            if edited:
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            await services.disable_alarm(call(alarm_id="idx-1"))
            for step in range(2):
                if partial and step == 0:
                    account["publish_alarm_cancellations"]([event], set())
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                assert services.hass.bus.async_fire.call_count == 1
                assert (
                    services.hass.bus.async_fire.call_args.kwargs["event_data"][
                        "event"
                    ]["status"]
                    == "ON"
                )
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                    == "OFF"
                )
            if not edited:
                read.return_value = [{**event, "version": "bad"}]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                    == "OFF"
                )
                read.return_value = [{**event, "version": "45"}]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "ON"
                )


@pytest.mark.asyncio
async def test_invalid_date_does_not_confirm():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(recurringPattern=None, rRuleData=None)
        with (
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                side_effect=[
                    [{**alarm, "originalDate": "2026-02-31"}],
                    [{**alarm, "originalDate": "2027-01-15"}],
                ],
            ),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            for pending in (True, False):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert bool(account["unsettled_edits"]) is pending
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["originalDate"]
                    != "2026-02-31"
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [True, False])
async def test_alarm_replacement_after_write(deleted):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(status="OFF", version="42")
        other = {**alarm, "id": "replacement", "status": "ON", "version": "1"}
        with (
            patch.object(AlexaAPI, "delete_notification", return_value=True),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI, "get_notifications", return_value=[alarm.copy()]
            ) as read,
        ):
            if deleted:
                await services.delete_alarm(call(alarm_id="idx-1"))
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert not account["notifications"].get(SERIAL, {}).get("Alarm")
            else:
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            read.return_value = [other]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"]
                == "replacement"
            )
            assert not account.get("unsettled_edits")


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize(
    "rule",
    [
        {"byWeekDays": ["XX"]},
        {"byWeekDays": 1},
        "bad",
        {"nextTriggerTimes": 42},
        {"byWeekDays": ["SU"]},
    ],
)
async def test_recurrence_publication(partial, rule):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="41", rRuleData={"byWeekDays": ["MO"]})
        changed = {**alarm, "status": "OFF", "version": "43", "rRuleData": rule}
        if partial:
            account["publish_alarm_cancellations"]([changed], set())
        else:
            with patch.object(AlexaAPI, "get_notifications", return_value=[changed]):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
        updated = account["notifications"][SERIAL]["Alarm"]["idx-1"]
        assert updated["status"] == "OFF"
        assert updated["rRuleData"] == (
            rule if rule == {"byWeekDays": ["SU"]} else alarm["rRuleData"]
        )


@pytest.mark.asyncio
async def test_past_time_on_preserved_date():
    services, _, _ = services_with_timezone(
        {**ALARM, "originalDate": "2026-10-20", "status": "ON"}
    )
    with patch.object(AlexaAPI, "update_alarm", return_value=True) as update:
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(6, 30)))
    assert update.await_args.args[2] == "2026-10-21T06:30:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [True, False])
async def test_new_identity_during_restore(invalid):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        other = {
            **alarm,
            "id": "replacement",
            "version": "43",
            "status": "ON",
            "rRuleData": "broken" if invalid else {"byWeekDays": ["MO"]},
        }

        async def edit(*args):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[other]),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
            pytest.raises(HomeAssistantError, match="replaced"),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        off.assert_not_awaited()
        observed = (
            account["notifications"].get(SERIAL, {}).get("Alarm", {}).get("idx-1")
        )
        if invalid:
            assert not observed
        else:
            assert observed["id"] == "replacement" and observed["status"] == "ON"


@pytest.mark.asyncio
async def test_replacement_does_not_inherit_dismissal():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[{**alarm, "id": "other", "version": "43"}],
            ),
        ):
            await services.disable_alarm(call(alarm_id="idx-1"))
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            services.hass.bus.async_fire.assert_not_called()
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "ON"


@pytest.mark.asyncio
async def test_failed_compensation_notifies_automation():
    services, _, _ = services_with_timezone(RECURRING_ALARM)

    async def edit(*args):
        assert await services.disable_alarm(call(alarm_id="idx-1"))
        return True

    with (
        patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        patch.object(AlexaAPI, "disable_alarm", side_effect=[True, False, False]),
        patch("asyncio.sleep", new=AsyncMock()),
        pytest.raises(HomeAssistantError, match="may be enabled"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    services.hass.bus.async_fire.assert_any_call(
        "alexa_media_alarm_restore_failed",
        {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["edit", "retry", "response"])
@pytest.mark.parametrize("reuse_account", [True, False])
async def test_reload_during_alarm_restore(stage, reuse_account):
    """A replacement runtime can enable this alarm before old cleanup resumes."""
    services, login, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    account = get_account(services.hass, login.email)

    def reload_entry():
        if reuse_account:
            account["alarm_writes"] = {}
        else:
            # Even a shallow copy retaining the old locks is a new account.
            lookup.return_value = dict(account)

    async def edit(*args, **kwargs):
        if stage == "edit":
            reload_entry()
        return True

    async def cancel(*args, **kwargs):
        reload_entry()
        return stage != "retry"

    with (
        patch(
            "custom_components.alexa_media.services.get_account_or_none",
            return_value=account,
        ) as lookup,
        patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        patch.object(AlexaAPI, "disable_alarm", side_effect=cancel) as off,
        patch("asyncio.sleep", new=AsyncMock()),
        pytest.raises(HomeAssistantError, match="reload"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    assert off.await_count == (0 if stage == "edit" else 1)
    services.hass.bus.async_fire.assert_any_call(
        "alexa_media_alarm_restore_failed",
        {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
    )


@pytest.mark.asyncio
async def test_reload_during_superseded_enable():
    """Only the explicit cancellation may send OFF before a new enable."""
    services, login, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    account = get_account(services.hass, login.email)
    commands = []

    async def enable(*args):
        commands.append("ON")
        if len(commands) == 1:
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            account["alarm_writes"] = {}
            assert await services.enable_alarm(call(alarm_id="idx-1"))
        return True

    async def cancel(*args):
        commands.append("OFF")
        return True

    with (
        patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
        patch.object(AlexaAPI, "disable_alarm", side_effect=cancel),
        pytest.raises(HomeAssistantError, match="reload"),
    ):
        await services.enable_alarm(call(alarm_id="idx-1"))
    assert commands == ["ON", "OFF", "ON"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_partial_alarm_identity_refresh(legacy):
    """Keep known identities, update legacy sensors and process sibling alarms."""
    async with notification_workers() as (services, login, account, alarm, _):
        if legacy:
            alarm.pop("id")
        incomplete = {k: v for k, v in alarm.items() if k != "id"}
        sibling = {**alarm, "id": "other", "notificationIndex": "idx-2"}
        with patch.object(
            AlexaAPI,
            "get_notifications",
            return_value=[{**incomplete, "status": "OFF"}, sibling],
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
        records = account["notifications"][SERIAL]["Alarm"]
        assert records["idx-2"]["id"] == "other"
        assert records["idx-1"].get("id") == alarm.get("id")
        assert records["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
async def test_display_retry_during_alarm_edit():
    """Defer display recovery through OFF, then close the scheduling gap."""
    from custom_components.alexa_media import display

    services, login, _ = services_with_timezone({**RECURRING_ALARM, "status": "OFF"})
    account = get_account(services.hass, login.email)
    account["config_entry"] = MagicMock(entry_id="display-test")
    account["devices"]["media_player"][SERIAL].update(
        serialNumber=SERIAL,
        deviceAccountId="test-account",
        accountName="Kitchen Echo",
        deviceFamily="ECHO_SHOW",
    )
    account["display_probe_pending"] = {SERIAL}
    entries = services.hass.config_entries
    entries.async_get_entry = MagicMock(return_value=MagicMock(disabled_by=None))
    entries.async_schedule_reload = MagicMock()
    attempts = []

    async def write(*args):
        later.call_args.args[2](None)
        attempts.append(entries.async_schedule_reload.call_count)
        return True

    with (
        patch.object(display, "_DISPLAY_RELOAD_BUDGET", {}),
        patch.object(display, "_DISPLAY_PENDING", {}),
        patch.object(display, "async_call_later") as later,
        patch.object(AlexaAPI, "update_alarm", side_effect=write) as update,
        patch.object(AlexaAPI, "disable_alarm", side_effect=write),
    ):
        display._schedule_display_reload(services.hass, account)
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
        assert attempts == [0, 0]
        assert later.call_count == 3
        later.call_args.args[2](None)
        entries.async_schedule_reload.assert_called_once_with("display-test")
        with pytest.raises(HomeAssistantError, match="reload"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(9, 30))
            )
        update.assert_awaited_once()
        account["todo_forwarded"] = True
        entry = account["config_entry"]
        entry.data = {"email": login.email}
        entry.runtime_data = account
        entries.async_forward_entry_unload = AsyncMock(return_value=False)
        assert not await integration.async_unload_entry(services.hass, entry)
        assert not account.get("display_reload_scheduled")


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["41", "42", "43"])
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("first_partial", [True, False])
async def test_idless_off_then_confirmed_dismissal(version, partial, first_partial):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()
        incomplete = {**alarm, "status": "OFF", "version": version}
        incomplete.pop("id")
        complete = {**alarm, "status": "OFF", "version": "43"}
        with patch.object(AlexaAPI, "get_notifications") as read:
            for index, row in enumerate([incomplete, incomplete, complete, complete]):
                if (partial and index == 2) or (first_partial and index < 2):
                    integration.async_dispatcher_send.reset_mock()
                    account["publish_alarm_cancellations"]([row], set())
                    if index == 0 and version != "41":
                        signal = integration.async_dispatcher_send.call_args.args[2]
                        assert signal["alarm_changed"] == (SERIAL, "idx-1")
                        assert (
                            signal["notification_update"]["dopplerId"][
                                "deviceSerialNumber"
                            ]
                            == SERIAL
                        )
                else:
                    read.return_value = [row]
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                observed = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert observed["status"] == (
                    "ON" if index < 2 and version == "41" else "OFF"
                )
                assert services.hass.bus.async_fire.call_count == int(index >= 2)
        assert_dismissal(services, SERIAL, "43")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["ON", "OFF"])
@pytest.mark.parametrize("partial", [True, False])
async def test_idless_schedule_confirmation(initial, partial):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status=initial)
        incomplete = {**alarm, "status": "OFF", "version": "46"}
        incomplete.pop("id")
        incomplete.update(
            musicAlarmId="00000000-0000-4000-8000-000000000003",
            musicEntity="Radio Test",
        )
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            for clock in ("07:30:00.000", "08:30:00.000"):
                read.return_value = [{**incomplete, "originalTime": clock}]
                if partial:
                    account["publish_alarm_cancellations"](read.return_value, set())
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                if clock.startswith("07"):
                    with pytest.raises(HomeAssistantError, match="refresh"):
                        await services.enable_alarm(call(alarm_id="idx-1"))
                    # A blocked enable queues its own refresh. Finish it with
                    # the mismatching schedule before publishing confirmation.
                    await account["notifications_refresh_task"]
                    assert (SERIAL, "idx-1") in account["unsettled_edits"]
                    enable.assert_not_awaited()
            services.hass.bus.async_fire.reset_mock()
            integration.async_dispatcher_send.reset_mock()
            for version, state in [
                ("43", "ON"),
                ("43", "ON"),
                ("44", "OFF"),
                ("44", "ON"),
                ("46", "ON"),
            ]:
                older = {
                    **alarm,
                    "version": version,
                    "status": state,
                    "originalTime": "07:30:00.000",
                }
                if partial:
                    account["publish_alarm_cancellations"](
                        [{**older, "status": "OFF"}], set()
                    )
                read.return_value = [older]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["originalTime"] == "08:30:00.000"
                assert current["status"] == "OFF"
            assert services.hass.bus.async_fire.call_count == int(initial == "ON")
            if initial == "ON":
                assert_dismissal(services, SERIAL, "43")
                signals = [
                    item.args[2]["alarm_dismissed"]
                    for item in integration.async_dispatcher_send.call_args_list
                    if "alarm_dismissed" in item.args[2]
                ]
                assert signals == [(SERIAL, alarm["id"])]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            assert enable.await_args.args[2].endswith("T08:30:00")
            assert enable.await_args.args[3] == "MUSIC-" + incomplete["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["revert", "enable", "same"])
async def test_idless_recovery(kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        row = {**alarm, "version": "42" if kind == "same" else "46"}
        row.pop("id")
        if kind == "same":
            row["originalTime"] = "08:30:00.000"

        async def enable(*args):
            await services.disable_alarm(call(alarm_id="idx-1"))
            return True

        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "get_notifications", return_value=[row]) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
        ):
            if kind == "enable":
                with pytest.raises(HomeAssistantError, match="superseded"):
                    await services.enable_alarm(call(alarm_id="idx-1"))
            else:
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            for step in range(3):
                if step == 1 and kind == "same":
                    read.return_value = [
                        {
                            **alarm,
                            "status": "ON",
                            "version": "43",
                            "originalTime": "08:30:00.000",
                        }
                    ]
                if step == 2:
                    clock.return_value += 301
                    read.return_value = [{**row, "version": "46"}]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert bool(account["unsettled_edits"]) == (step < 2)
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                    == "OFF"
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_idless_confirmation_after_relogin(partial):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        confirmed = {**alarm, "version": "46", "originalTime": "08:30:00.000"}
        incomplete = {**confirmed}
        incomplete.pop("id")
        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[incomplete]
            ) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            old_publisher = account["publish_alarm_cancellations"]
            entry = MagicMock(data={"email": login.email, "url": login.url}, options={})
            with patch.object(integration, "AlexaMediaCoordinator", MagicMock):
                await integration.setup_alexa(services.hass, entry, login)
            for record in [{**alarm, "version": "44"}, confirmed]:
                read.return_value = [record]
                if partial:
                    account["publish_alarm_cancellations"]([record], set())
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                old_publisher([{**alarm, "version": "44"}], set())
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["originalTime"] == "08:30:00.000"
            assert current["version"] == "46"
            del services._verify_alarm
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(9, 30))
            )
            assert update.await_args.args[2].endswith("T09:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize("music", [True, False])
async def test_idless_external_change(status, music):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        if not music:
            alarm.update(type="Alarm", musicAlarmId=None, musicEntity=None)
        row = {
            **alarm,
            "version": "46",
            "originalTime": "08:30:00.000",
            "status": status,
        }
        row.pop("id")
        row.pop("recurringPattern", None)
        row.pop("rRuleData", None)
        if music:
            row.update(
                musicAlarmId="00000000-0000-4000-8000-000000000002",
                musicEntity="Radio Test",
            )
            sound = "MUSIC-" + row["musicAlarmId"]
        else:
            row["sound"] = {"id": "system_alerts_melodic_03"}
            sound = row["sound"]["id"]
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[row]) as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            for observation in (row, {**alarm, "version": "44"}, row):
                read.return_value = [observation]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["status"] == status
                assert not current.get("recurringPattern")
                assert not current.get("rRuleData")
                assert current["originalTime"] == "08:30:00.000"
                assert current["id"] == alarm["id"]
            if status == "OFF":
                assert await services.enable_alarm(call(alarm_id="idx-1"))
                assert enable.await_args.args[2].endswith("T08:30:00")
                assert enable.await_args.args[3] == sound


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("initial", ["ON", "OFF"])
@pytest.mark.parametrize("next_version", ["43", "45"])
async def test_idless_active_dismissal(initial, partial, next_version):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status=initial)
        identified = {
            **alarm,
            "status": "ON",
            "version": "43",
            "originalTime": "08:30:00.000",
        }
        missing = {**identified}
        missing.pop("id")
        services.hass.bus.async_fire.reset_mock()
        del services._verify_alarm
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[missing]) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert services.hass.bus.async_fire.call_count == int(initial == "ON")
            if initial == "ON":
                assert_dismissal(services, SERIAL, "43")
                assert not services.hass.bus.async_fire.call_args.kwargs["event_data"][
                    "event"
                ].get("id")
            identified["version"] = next_version
            for _ in range(2):
                read.return_value = [identified]
                if partial:
                    account["publish_alarm_cancellations"]([identified], set())
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert (
                    current["originalTime"] == "08:30:00.000"
                    and current["status"] == "ON"
                )
                if not partial or next_version == "43":
                    assert current["version"] == next_version
                assert services.hass.bus.async_fire.call_count == int(initial == "ON")
            if initial == "ON":
                assert_dismissal(services, SERIAL, "43")
            read.return_value = [missing]
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(9, 30))
                )
            update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [None, "", " ", False, []])
async def test_edit_requires_stable_identity(identity):
    alarm = {**RECURRING_ALARM, "id": identity, "status": "OFF"}
    services, _, _ = services_with_timezone(alarm)
    del services._verify_alarm
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm.copy()]),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        pytest.raises(HomeAssistantError, match="ID"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    update.assert_not_awaited()
    off.assert_not_awaited()


@pytest.mark.asyncio
async def test_unverified_owner_during_enable():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.pop("id")
        alarm["status"] = "OFF"

        async def enable(*args):
            await services.disable_alarm(call(alarm_id="idx-1"))
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            return True

        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[{**alarm, "id": "first", "status": "ON"}],
            ),
            patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
            pytest.raises(HomeAssistantError, match="may be enabled"),
        ):
            await services.enable_alarm(call(alarm_id="idx-1"))
        off.assert_awaited_once()
        services.hass.bus.async_fire.assert_any_call(
            "alexa_media_alarm_restore_failed",
            {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [None, "identified", "index", "label"])
async def test_active_after_index_only_restore(duplicate):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        row = {**alarm, "version": "46", "originalTime": "08:30:00.000", "status": "ON"}
        if duplicate != "identified":
            row.pop("id")
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=(
                    [
                        row.copy(),
                        {**row, "sound": {**row["sound"], "displayName": "other"}},
                    ]
                    if duplicate == "label"
                    else [row.copy() for _ in range(2 if duplicate else 1)]
                ),
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if duplicate:
                clock.return_value += 61
            for status in ("OFF", "ON"):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["status"] == status
                clock.return_value += 61
            assert current["originalTime"] == row["originalTime"]
            assert not account["unsettled_edits"]
            with patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable:
                assert await services.enable_alarm(call(alarm_id="idx-1"))
                assert enable.await_args.args[2].endswith("T08:30:00")
                assert enable.await_args.args[3] == "MUSIC-" + alarm["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("lost", [False, True])
async def test_manual_correction_after_edit(partial, lost):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        corrected = {**alarm, "version": "47", "originalTime": "09:15:00.000"}
        corrected.pop("id")

        async def edit(*_args):
            if lost:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
            return True

        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "get_notifications", return_value=[corrected]),
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            request = call(alarm_id="idx-1", time=datetime.time(8, 30))
            if lost:
                with pytest.raises(HomeAssistantError):
                    await services.update_alarm(request)
            else:
                await services.update_alarm(request)
            for step in range(1 if lost else 2):
                if partial:
                    account["publish_alarm_cancellations"]([corrected], set())
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                if not lost and step == 0:
                    assert account["unsettled_edits"]
                    clock.return_value += 301
            assert not account["unsettled_edits"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            assert enable.await_args.args[2].endswith("T09:15:00")
            assert enable.await_args.args[3] == "MUSIC-" + alarm["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_first", [True, False])
async def test_skip_and_edit_share_alarm_lock(edit_first):
    async with notification_workers() as (services, login, account, alarm, _):
        edit_call = call(alarm_id="idx-1", time=datetime.time(8, 30))
        skip_call = call(alarm_id=alarm["id"])

        async def first(*args):
            with pytest.raises(HomeAssistantError, match="in progress"):
                if edit_first:
                    await services.skip_next_alarm(skip_call)
                else:
                    await services.update_alarm(edit_call)
            return True

        with (
            patch.object(
                AlexaAPI,
                "update_alarm",
                side_effect=first if edit_first else None,
                return_value=True,
            ) as update,
            patch.object(
                AlexaAPI,
                "skip_next_alarm",
                side_effect=None if edit_first else first,
                return_value=True,
            ) as skip,
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[{**alarm, "originalTime": "08:30:00.000"}],
            ),
        ):
            if edit_first:
                await services.update_alarm(edit_call)
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await services.skip_next_alarm(skip_call)
                skip.assert_not_awaited()
                await account["notifications_refresh_task"]
                assert await services.skip_next_alarm(skip_call)
            else:
                assert await services.skip_next_alarm(skip_call)
                update.assert_not_awaited()
            skip.assert_awaited_once_with(login, "idx-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("in_flight", [False, True])
async def test_skip_during_other_alarm_refresh(in_flight):
    async with notification_workers() as (services, login, account, alarm, _):
        started = asyncio.Event()
        resume = asyncio.Event()
        sibling = {
            **alarm,
            "id": "second",
            "notificationIndex": "idx-2",
            "status": "OFF",
        }

        async def read(*args):
            started.set()
            await resume.wait()
            return [alarm, sibling]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=read),
            patch.object(AlexaAPI, "skip_next_alarm", return_value=True) as skip,
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "disable_alarm"
            )
            try:
                if in_flight:
                    await asyncio.wait_for(started.wait(), timeout=1)
                assert await services.skip_next_alarm(call(alarm_id=alarm["id"]))
                skip.assert_awaited_once_with(login, "idx-1")
            finally:
                resume.set()
                await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False, "returns"])
async def test_missing_alarm_during_enable_compensation(missing):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["status"] = "OFF"

        row = {**alarm, "status": "ON", "version": "47"}
        row.pop("id")

        async def enable(*args):
            await services.disable_alarm(call(alarm_id="idx-1"))
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            if missing == "returns":
                assert "idx-1" not in account["notifications"].get(SERIAL, {}).get(
                    "Alarm", {}
                )
                read.return_value = [alarm.copy()]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"]
                    == alarm["id"]
                )
            return True

        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[] if missing else [row]
            ) as read,
            patch.object(AlexaAPI, "enable_alarm", side_effect=enable),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
            pytest.raises(HomeAssistantError, match="may be enabled"),
        ):
            await services.enable_alarm(call(alarm_id="idx-1"))
        off.assert_awaited_once()
        services.hass.bus.async_fire.assert_any_call(
            "alexa_media_alarm_restore_failed",
            {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("identity", ["old-id", 123])
async def test_remembered_id_cannot_target_successor(partial, identity):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(id=identity, version="42")
        row = {
            **alarm,
            "version": "44",
            "originalTime": "09:15:00.000",
            "status": "OFF",
        }
        row.pop("id")
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[row]) as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            for record in (row, {**alarm, "version": "43"}, {**row, "id": identity}):
                if partial:
                    account["publish_alarm_cancellations"]([record], set())
                else:
                    read.return_value = [record]
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                if record.get("version") == "44" and "id" in record:
                    assert await services.disable_alarm(call(alarm_id=str(identity)))
                else:
                    with pytest.raises(HomeAssistantError, match="ID"):
                        await services.disable_alarm(call(alarm_id=str(identity)))
                    off.assert_not_awaited()
            off.assert_awaited_once_with(login, "idx-1")


@pytest.mark.asyncio
async def test_consecutive_index_only_dismissal():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "originalTime": "08:30:00.000"}
        row.pop("id")
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            for version, identified, count in [
                ("44", False, 0),
                ("45", False, 1),
                ("45", True, 1),
            ]:
                current = {**row, "version": version}
                if identified:
                    current["id"] = alarm["id"]
                read.return_value = [current]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert services.hass.bus.async_fire.call_count == count
            assert_dismissal(services, SERIAL, "45")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["full", "partial_off", "confirmed", "switch"])
async def test_partial_identity_requires_current_confirmation(path):
    """An old row must not reauthorize a command against a reused index."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        client = MagicMock(
            unique_id=SERIAL, device_serial_number=SERIAL, available=True
        )
        switch = AlarmSwitch(account, client, "idx-1")
        assert switch.available
        row = {**alarm, "version": "44"}
        row.pop("id")
        publish = account["publish_alarm_cancellations"]
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):

            async def refresh(record):
                read.return_value = [record]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]

            if path == "confirmed":
                await refresh({**row, "version": "43"})
            integration.async_dispatcher_send.reset_mock()
            publish([row], set())
            if path == "switch":
                assert not switch.available
                assert integration.async_dispatcher_send.call_args.args[2][
                    "alarm_changed"
                ] == (SERIAL, "idx-1")
                for toggle in (switch.async_turn_on, switch.async_turn_off):
                    with pytest.raises(HomeAssistantError, match="changed"):
                        await toggle()
            elif path == "partial_off":
                publish([{**alarm, "version": "43", "status": "OFF"}], set())
            elif path == "confirmed":
                await refresh({**alarm, "version": "43"})
            else:
                await refresh(alarm.copy())
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.disable_alarm(call(alarm_id=alarm["id"]))
            off.assert_not_awaited()
            assert not switch.available
            await refresh({**alarm, "version": "44"})
            assert switch.available
            assert await services.disable_alarm(call(alarm_id=alarm["id"]))
            off.assert_awaited_once_with(login, "idx-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("by_index", [False, True])
@pytest.mark.parametrize("during", [False, True])
async def test_partial_identity_blocks_edit(by_index, during):
    """The selector cannot waive identity confirmation, even mid-preflight."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        del services._verify_alarm
        row = {**alarm, "version": "44", "originalTime": "09:15:00.000"}
        row.pop("id")
        publish = account["publish_alarm_cancellations"]
        request = call(
            alarm_id="idx-1" if by_index else alarm["id"], time=datetime.time(10, 30)
        )

        async def stale(_login):
            if during:
                publish([row], set())
            return [alarm.copy()]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=stale) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        ):
            if not during:
                publish([row], set())
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.update_alarm(request)
            update.assert_not_awaited()
            read.side_effect = None
            read.return_value = [{**row, "id": alarm["id"]}]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert await services.update_alarm(request)
            update.assert_awaited_once()
            assert update.await_args.args[2].endswith("T10:30:00")
            assert update.await_args.args[4] == "MUSIC-" + alarm["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,method",
    [
        ("delete_alarm", "delete_notification"),
        ("enable_alarm", "enable_alarm"),
        ("skip_next_alarm", "skip_next_alarm"),
        ("disable_alarm", "disable_alarm"),
    ],
)
async def test_partial_identity_index_commands(action, method):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "version": "44", "originalTime": "09:15:00.000"}
        row.pop("id")
        account["publish_alarm_cancellations"]([row], set())
        with patch.object(AlexaAPI, method, return_value=True) as command:
            if action == "disable_alarm":
                assert await services.disable_alarm(call(alarm_id="idx-1"))
                command.assert_awaited_once_with(login, "idx-1")
            else:
                with pytest.raises(HomeAssistantError, match="ID|refresh"):
                    await getattr(services, action)(call(alarm_id="idx-1"))
                command.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("status", ["ON", "SNOOZED"])
@pytest.mark.parametrize("version", ["43", "44"])
async def test_one_off_dismissal_without_id(partial, status, version):
    """Report a dismissal once, even if the same version later includes an ID."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status=status, recurringPattern=None)
        row = {**alarm, "version": version, "status": "OFF"}
        row.pop("id")
        row.pop("recurringPattern")
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            for index, record in enumerate([row, row, {**row, "id": alarm["id"]}]):
                if partial and index == 0:
                    account["publish_alarm_cancellations"]([record], set())
                else:
                    read.return_value = [record]
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["status"] == "OFF"
                assert services.hass.bus.async_fire.call_count == int(version == "43")
                if version == "43":
                    assert_dismissal(services, SERIAL, version)
                    event = services.hass.bus.async_fire.call_args.kwargs["event_data"][
                        "event"
                    ]
                    assert "id" not in event
                    assert event["musicAlarmId"] == alarm["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["monthly", "incomplete"])
async def test_index_dismissal_follow_up(kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(
            version="42",
            status="ON",
            recurringPattern="P1M" if kind == "monthly" else None,
        )
        row = {**alarm, "version": "43", "status": "ON" if kind == "monthly" else "OFF"}
        row.pop("id")
        first = row.copy()
        if kind == "incomplete":
            first.pop("originalTime")
            first.pop("originalDate")
            first.pop("date_time")
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            for index, record in enumerate(
                [first, row, row, {**row, "id": alarm["id"]}]
            ):
                read.return_value = [record]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                if index or kind == "monthly":
                    services.hass.bus.async_fire.assert_called_once()
                    assert_dismissal(services, SERIAL, "43")
                    assert (
                        "id"
                        not in services.hass.bus.async_fire.call_args.kwargs[
                            "event_data"
                        ]["event"]
                    )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("kind", ["different_type", "lower_version"])
async def test_index_successor_revokes_identity(partial, kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "version": "1" if kind == "lower_version" else "43"}
        row.pop("id")
        if kind == "different_type":
            row.update(type="Alarm", musicEntity=None, musicAlarmId=None)
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[row]),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            if partial:
                account["publish_alarm_cancellations"]([row], set())
            else:
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.disable_alarm(call(alarm_id=alarm["id"]))
            off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_id, later_id", [(True, True), (False, False), (True, False), (False, True)]
)
@pytest.mark.parametrize("acknowledged", [False, True])
async def test_original_on_after_edit(first_id, later_id, acknowledged):
    async def edit(*args):
        if not acknowledged:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        return True

    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        row = {**alarm, "version": "46", "status": "ON"}
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            request = call(alarm_id="idx-1", time=datetime.time(8, 30))
            if acknowledged:
                assert await services.update_alarm(request)
            else:
                with pytest.raises(HomeAssistantError):
                    await services.update_alarm(request)
            for elapsed, status in [(0, "OFF"), (61, "ON"), (301, "ON")]:
                current = row.copy()
                if not (first_id if elapsed == 0 else later_id):
                    current.pop("id")
                read.return_value = [current]
                clock.return_value = 1000 + elapsed
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
                    == status
                )
                assert bool(account["unsettled_edits"]) == (
                    elapsed == 0 or (acknowledged and elapsed < 300)
                )


@pytest.mark.asyncio
async def test_partial_timer_cannot_revoke_alarm_identity():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        timer = {
            "type": "Timer",
            "status": "ON",
            "notificationIndex": "idx-1",
            "version": "44",
            "deviceSerialNumber": SERIAL,
        }
        account["publish_alarm_cancellations"]([timer], set())
        with patch.object(AlexaAPI, "disable_alarm", return_value=True) as off:
            assert await services.disable_alarm(call(alarm_id=alarm["id"]))
            off.assert_awaited_once_with(login, "idx-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("by_index", [True, False])
async def test_music_alarm_edit_after_full_refresh(by_index):
    async with notification_workers() as (services, login, account, alarm, _):
        del services._verify_alarm
        row = {**alarm, "version": "42"}
        account["notifications"] = {}
        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[row.copy()]
            ) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["type"]
                == "MusicAlarm"
            )
            read.return_value = [row.copy()]
            assert await services.update_alarm(
                call(
                    alarm_id="idx-1" if by_index else row["id"],
                    time=datetime.time(8, 30),
                )
            )
            assert read.await_count == 2
            update.assert_awaited_once()
            assert update.await_args.args[1] == "idx-1"
            assert update.await_args.args[4] == "MUSIC-" + row["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during", [False, True])
async def test_index_dismissal_across_disable(during):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON", recurringPattern=None)
        row = {**alarm, "version": "43", "status": "OFF"}
        row.pop("id")
        services.hass.bus.async_fire.reset_mock()

        async def refresh():
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]

        async def disable(*args):
            if during:
                await refresh()
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[row]) as read,
            patch.object(AlexaAPI, "disable_alarm", side_effect=disable),
        ):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            if not during:
                await refresh()
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, "43")
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["version"] == "43"
            for version in ("43", "45"):
                read.return_value = [{**row, "version": version, "id": alarm["id"]}]
                await refresh()
                services.hass.bus.async_fire.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("requested", [True, False])
@pytest.mark.parametrize("partial", [True, False, "same_echo", "identified"])
async def test_dismissal_during_reversion_guard(recurring, requested, partial):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        if not recurring:
            alarm["recurringPattern"] = None
        active = {**alarm, "version": "46", "status": "ON"}
        active.pop("id")
        stopped = {**active, "status": "ON" if recurring else "OFF", "version": "47"}
        if requested:
            stopped["originalTime"] = "08:30:00.000"
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            services.hass.bus.async_fire.reset_mock()
            for elapsed, row in [
                (0, active),
                (61, active),
                (70, stopped),
                (71, stopped),
                (301, stopped),
            ]:
                clock.return_value = 1000 + elapsed
                read.return_value = [row]
                if partial and elapsed == 70:
                    account["publish_alarm_cancellations"](
                        [
                            (
                                {**row, "id": alarm["id"]}
                                if partial == "identified"
                                else row
                            )
                        ],
                        {SERIAL} if partial in ("same_echo", "identified") else set(),
                    )
                else:
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                if elapsed >= 70:
                    services.hass.bus.async_fire.assert_called_once()
                    assert_dismissal(services, SERIAL, "47")
                    assert current["version"] == "47"
                assert bool(account["unsettled_edits"]) == (
                    elapsed < (71 if requested else 300)
                )
                if requested and elapsed >= 71:
                    assert current["originalTime"] == stopped["originalTime"]


@pytest.mark.asyncio
@pytest.mark.parametrize("identified", [True, False])
@pytest.mark.parametrize("next_version", ["43", "45"])
@pytest.mark.parametrize("epoch", [False, True])
async def test_same_echo_superseded_dismissal(identified, next_version, epoch):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON", recurringPattern=None)
        other = {**alarm, "id": "second", "notificationIndex": "idx-2"}
        account["notifications"][SERIAL]["Alarm"]["idx-2"] = other
        row = {**alarm, "version": "43", "status": "OFF"}
        if epoch:
            row.pop("originalTime")
            row.pop("originalDate")
            row.pop("date_time")
            row["alarmTime"] = 1792564200000
        if not identified:
            row.pop("id")
        services.hass.bus.async_fire.reset_mock()
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                await services.disable_alarm(call(alarm_id="second"))
                schedule(services.hass, login.email, SERIAL, "push")
                return [row, other.copy()]
            current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            assert (current["status"], current["version"]) == ("OFF", "43")
            return [
                {**alarm, "status": "OFF", "version": next_version},
                {**other, "status": "OFF", "version": "44"},
            ]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, "43")
            assert account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["newer", "confirmed", "off"])
@pytest.mark.parametrize("identified", [True, False])
async def test_sibling_dismissal_evidence(prior, identified):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "version": "44"}
        row.pop("id")
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            if prior == "newer":
                alarm["recurringPattern"] = row["recurringPattern"] = None
                account["publish_alarm_cancellations"]([row], set())
            elif prior == "confirmed":
                read.return_value = [row]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
            else:
                await services.disable_alarm(call(alarm_id="idx-1"))
            services.hass.bus.async_fire.reset_mock()
            version = "45" if prior == "confirmed" else "43"
            dismissal = {
                **row,
                "version": version,
                "status": "OFF" if prior == "newer" else "ON",
            }
            if identified:
                dismissal["id"] = alarm["id"]
            account["publish_alarm_cancellations"]([dismissal], {SERIAL})
            if prior == "newer":
                services.hass.bus.async_fire.assert_not_called()
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "ON"
                )
                return
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, version)
            if prior == "confirmed":
                read.return_value = [{**row, "id": alarm["id"]}]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["version"]
                    == "45"
                )
            read.return_value = [{**dismissal, "id": alarm["id"]}]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == (
                "OFF" if prior == "off" else "ON"
            )
            services.hass.bus.async_fire.assert_called_once()
            assert (SERIAL, "idx-1") not in account["unverified_alarm_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recurring", [True, False])
@pytest.mark.parametrize(
    "partial,followup",
    [
        (True, "identified"),
        (False, "identified"),
        (True, "index"),
        (False, "index"),
        (False, "during"),
    ],
)
@pytest.mark.parametrize("clock", ["local", "epoch", "missing"])
async def test_dismissal_in_restore_window(recurring, partial, followup, clock):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        if not recurring:
            alarm["recurringPattern"] = None

        async def edit(*args):
            await services.disable_alarm(call(alarm_id="idx-1"))
            if followup == "during":
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
            return True

        row = {**alarm, "version": "43", "status": "ON" if recurring else "OFF"}
        row.pop("id")
        row["originalTime"] = "08:30:00.000"
        complete = row.copy()
        if clock != "local":
            for field in ("originalTime", "originalDate", "date_time"):
                row.pop(field, None)
            if clock == "epoch":
                row["alarmTime"] = 1792571400000
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[row]),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
        ):
            services.hass.bus.async_fire.reset_mock()
            request = call(alarm_id="idx-1", time=datetime.time(8, 30))
            if followup == "during":
                with pytest.raises(HomeAssistantError, match="may be enabled"):
                    await services.update_alarm(request)
                services.hass.bus.async_fire.assert_any_call(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
                )
            else:
                await services.update_alarm(request)
            if partial:
                account["publish_alarm_cancellations"]([row], {SERIAL})
            elif followup != "during":
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
            events = [
                item
                for item in services.hass.bus.async_fire.call_args_list
                if item.args[0] == "alexa_media_alarm_dismissal_event"
            ]
            assert len(events) == 1
            assert events[0].kwargs["event_data"]["event"]["version"] == "43"
            current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            assert (current["status"], current["version"]) == ("OFF", "43")
            assert account["unsettled_edits"]

            row.update(complete)
            if followup == "identified":
                row["id"] = alarm["id"]
            if not recurring:
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                assert not account["unsettled_edits"]
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["originalTime"]
                    == row["originalTime"]
                )
                assert services.hass.bus.async_fire.call_count == 1 + int(
                    followup == "during"
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("clock", ["local", "epoch", "missing"])
async def test_other_echo_recurring_dismissal(clock):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "version": "43", "originalTime": "09:15:00.000"}
        row.pop("id")
        complete = row.copy()
        if clock != "local":
            for field in ("originalTime", "originalDate", "date_time"):
                row.pop(field, None)
            if clock == "epoch":
                row["alarmTime"] = 1792571400000
        services.hass.bus.async_fire.reset_mock()
        for _ in range(2):
            account["publish_alarm_cancellations"]([row], {"other"})
            current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            assert current["originalTime"] == alarm["originalTime"]
            assert current["version"] == "43"
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, "43")

        with patch.object(AlexaAPI, "get_notifications") as read:
            for record in (complete, complete, {**complete, "id": alarm["id"]}):
                read.return_value = [record]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["originalTime"] == complete["originalTime"]
                services.hass.bus.async_fire.assert_called_once()
            assert (SERIAL, "idx-1") not in account["unverified_alarm_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("with_floor", [False, True])
async def test_identified_recurring_dismissal_without_clock(partial, with_floor):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        if with_floor:
            observed = {**alarm, "version": "44"}
            observed.pop("id")
            with patch.object(AlexaAPI, "get_notifications", return_value=[observed]):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
        version = "45" if with_floor else "43"
        row = {**alarm, "version": version}
        for field in ("originalTime", "originalDate", "date_time"):
            row.pop(field, None)
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            for index, record in enumerate(
                [
                    row,
                    row,
                    {**alarm, "version": version},
                    {**alarm, "version": str(int(version) + 2)},
                ]
            ):
                if partial and index == 0:
                    account["publish_alarm_cancellations"]([record], set())
                else:
                    read.return_value = [record]
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                services.hass.bus.async_fire.assert_called_once()
                assert_dismissal(services, SERIAL, version)
                current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert current["originalTime"] == alarm["originalTime"]
                assert current["version"] == record["version"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [True, False])
@pytest.mark.parametrize("omitted", [True, False])
async def test_unverified_successor_during_restore(retry, omitted):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        successor = {
            **alarm,
            "version": "1",
            "status": "ON",
            "originalTime": "11:15:00.000",
        }
        successor.pop("id")

        async def change(*args):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            return not retry

        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=[] if omitted else [successor],
            ),
            patch.object(
                AlexaAPI,
                "update_alarm",
                side_effect=None if retry else change,
                return_value=True,
            ),
            patch.object(
                AlexaAPI,
                "disable_alarm",
                side_effect=change if retry else None,
                return_value=True,
            ) as off,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            with pytest.raises(HomeAssistantError, match="may be enabled"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            assert off.await_count == int(retry)
            services.hass.bus.async_fire.assert_any_call(
                "alexa_media_alarm_restore_failed",
                {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("identified", [True, False])
async def test_dismissed_sensor_off_floor(identified):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        row = {**alarm, "version": "44", "status": "OFF"}
        row.pop("id")
        with (
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
            patch.object(AlexaAPI, "get_notifications", return_value=[row]),
        ):
            await services.disable_alarm(call(alarm_id="idx-1"))
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
        dismissal = {**row, "version": "45", "status": "ON"}
        if identified:
            dismissal["id"] = alarm["id"]
        services.hass.bus.async_fire.reset_mock()
        integration.async_dispatcher_send.reset_mock()
        for _ in range(2):
            account["publish_alarm_cancellations"]([dismissal], {SERIAL})
        signals = [
            item.args[2]["alarm_dismissed"]
            for item in integration.async_dispatcher_send.call_args_list
            if "alarm_dismissed" in item.args[2]
        ]
        assert signals == [(SERIAL, alarm["id"])]
        services.hass.bus.async_fire.assert_called_once()
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [set(), {SERIAL}])
async def test_superseded_identified_dismissal_during_edit(excluded):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        services.hass.bus.async_fire.reset_mock()

        async def edit(*args):
            for _ in range(2):
                account["publish_alarm_cancellations"](
                    [{**alarm, "version": "43", "originalTime": "10:30:00.000"}],
                    excluded,
                )
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, "43")
            current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            assert current["originalTime"] == alarm["originalTime"]
            assert account["unsettled_edits"]
            return True

        with patch.object(AlexaAPI, "update_alarm", side_effect=edit):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("pattern", [[], {}, False])
async def test_bad_recurring_sibling_preflight(protected, pattern):
    async with notification_workers() as (services, login, account, alarm, _):
        other = {
            **alarm,
            "id": "second",
            "deviceSerialNumber": "other",
            "version": "42",
        }
        account["notifications"]["other"] = {"Alarm": {"idx-1": other}}
        if protected:
            account["alarm_updates"] = {("other", "idx-1")}
        else:
            account["notifications_pending"].add("other")
        del services._verify_alarm
        bad = {**other, "version": "43", "recurringPattern": pattern}
        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[bad, alarm.copy()]
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
        ):
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            update.assert_awaited_once()
            assert account["notifications"]["other"]["Alarm"]["idx-1"] == other


@pytest.mark.asyncio
async def test_bad_sibling_preserves_valid_off():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        bad = {**alarm, "deviceSerialNumber": None}
        account["notifications"]["other"] = {
            "Alarm": {"idx-1": {**alarm, "deviceSerialNumber": "other"}}
        }
        integration.async_dispatcher_send.reset_mock()
        with patch.object(
            AlexaAPI,
            "get_notifications",
            return_value=[bad, {**alarm, "version": "44", "status": "OFF"}],
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            assert any(
                item.args[2].get("alarm_changed") == (SERIAL, "idx-1")
                for item in integration.async_dispatcher_send.call_args_list
            )
            assert "other" in account["notifications"]
            assert SERIAL in account["notifications_pending"]


@pytest.mark.asyncio
async def test_omitted_alarm_no_stable_disable():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        switch = AlarmSwitch(
            account,
            MagicMock(unique_id=SERIAL, device_serial_number=SERIAL, available=True),
            "idx-1",
        )

        async def edit(*args):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert not switch.available
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.disable_alarm(call(alarm_id=alarm["id"]))
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[]),
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            with pytest.raises(HomeAssistantError, match="missing.*Alexa app"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            off.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_key_preserves_matching_dismissal():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        services.hass.bus.async_fire.reset_mock()

        async def edit(*args):
            await services.disable_alarm(call(alarm_id=alarm["id"]))
            for _ in range(2):
                account["publish_alarm_cancellations"](
                    [{**alarm, "version": "43"}], {(SERIAL, "idx-1")}
                )
            services.hass.bus.async_fire.assert_called_once()
            assert_dismissal(services, SERIAL, "43")
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"] == "OFF"
            return True

        with (
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ON", "OFF"])
@pytest.mark.parametrize("omitted", [True, False, "replaced", "partial"])
async def test_preflight_return_after_refresh(status, omitted):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status=status, date_time="2026-10-21 06:30:00.000")
        del services._verify_alarm

        async def verify(_login):
            if read.await_count == 1:
                for _ in range(2):
                    account["schedule_notifications_refresh"](
                        services.hass, login.email, SERIAL, "push"
                    )
                    await account["notifications_refresh_task"]
                assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
            elif read.await_count == 2 and omitted:
                if omitted == "partial":
                    return [None, {**alarm, "id": "successor"}]
                return [{**alarm, "id": "successor"}] if omitted == "replaced" else []
            return [alarm.copy()]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=verify) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as put,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            edit = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if omitted:
                with pytest.raises(HomeAssistantError, match="changed"):
                    await edit
                put.assert_not_awaited()
                off.assert_not_awaited()
            else:
                assert await edit
                put.assert_awaited_once()
                assert off.await_count == int(status == "OFF")


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("full_observation", [True, False])
async def test_older_off_after_identity_observation(partial, full_observation):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", recurringPattern=None)
        observation = {**alarm, "version": "44"}
        observation.pop("id")
        if full_observation:
            with patch.object(
                AlexaAPI, "get_notifications", return_value=[observation]
            ):
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
        else:
            account["publish_alarm_cancellations"]([observation], set())
        assert account["unverified_alarm_ids"][(SERIAL, "idx-1")] == (alarm["id"], 44)
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            for version in ("43", "45" if full_observation else "44"):
                read.return_value = ([None] if partial else []) + [
                    {**alarm, "version": version, "status": "OFF"}
                ]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                cached = account["notifications"][SERIAL]["Alarm"]["idx-1"]
                assert cached["status"] == ("ON" if version == "43" else "OFF")
                services.hass.bus.async_fire.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [True, False])
@pytest.mark.parametrize("status", ["ON", "OFF"])
async def test_external_reschedule_with_bad_sibling(protected, status):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status=status)
        if protected:
            account["alarm_updates"] = {(SERIAL, "idx-1")}
        bad = {**alarm, "id": "second", "deviceSerialNumber": None}
        updated = {**alarm, "originalTime": "08:15:00.000", "version": "44"}
        with patch.object(AlexaAPI, "get_notifications", return_value=[bad, updated]):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            cached = account["notifications"][SERIAL]["Alarm"]["idx-1"]
            if status == "OFF" and not protected:
                with patch.object(
                    AlexaAPI, "enable_alarm", return_value=True
                ) as enable:
                    await services.enable_alarm(call(alarm_id="idx-1"))
                    assert enable.await_args.args[2].endswith("T08:15:00")
                    assert enable.await_args.args[3] == "MUSIC-" + alarm["musicAlarmId"]
            assert (
                cached["originalTime"]
                == (alarm if protected else updated)["originalTime"]
            )
            assert cached["musicAlarmId"] == alarm["musicAlarmId"]
            assert SERIAL in account["notifications_pending"]
            if not protected:
                assert cached["date_time"] == "2026-10-21 08:15:00.000"
                assert any(
                    item.args[2]
                    .get("notification_update", {})
                    .get("dopplerId", {})
                    .get("deviceSerialNumber")
                    == SERIAL
                    and item.args[2].get("alarm_changed") == (SERIAL, "idx-1")
                    for item in integration.async_dispatcher_send.call_args_list
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field", [("Timer", "remainingTime"), ("Reminder", "alarmTime")]
)
@pytest.mark.parametrize("change", ["cancel", "reschedule", "remove"])
async def test_bad_alarm_does_not_block_notifications(kind, field, change):
    async with notification_workers() as (services, login, account, alarm, _):
        bad = {**alarm, "deviceSerialNumber": None}
        old = {
            "deviceSerialNumber": SERIAL,
            "type": kind,
            "notificationIndex": "idx-2",
            "id": "other",
            "status": "ON",
            field: 120000 if kind == "Timer" else 1822222222000,
        }
        account["notifications"][SERIAL][kind] = {"idx-2": old}
        updated = {
            **old,
            field: old[field] + 60000,
            "status": "OFF" if change == "cancel" else "ON",
        }
        integration.async_dispatcher_send.reset_mock()
        rows = [bad] if change == "remove" else [bad, updated]
        if change == "cancel":
            rows.append({**updated, "type": "Reminder", "deviceSerialNumber": None})
        with patch.object(AlexaAPI, "get_notifications", return_value=rows):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
        device = account["notifications"][SERIAL]
        assert device.get(kind, {}).get("idx-2") == (
            None if change == "remove" else updated
        )
        assert device["Alarm"]["idx-1"] == alarm
        assert account["notifications"]["process_timestamp"]
        assert any(
            item.args[2]
            .get("notification_update", {})
            .get("dopplerId", {})
            .get("deviceSerialNumber")
            == SERIAL
            for item in integration.async_dispatcher_send.call_args_list
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["idle", "put", "retry"])
async def test_partial_replacement_blocks_original_id(during):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        successor = {**alarm, "id": "new-owner", "version": "1", "status": "ON"}

        async def change(*args):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"] == alarm["id"]
            )
            return during != "retry"

        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[None, successor]
            ) as read,
            patch.object(
                AlexaAPI,
                "update_alarm",
                side_effect=change if during == "put" else None,
                return_value=True,
            ),
            patch.object(
                AlexaAPI,
                "disable_alarm",
                side_effect=change if during == "retry" else None,
                return_value=True,
            ) as off,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            if during == "idle":
                integration.async_dispatcher_send.reset_mock()
                await change()
                assert any(
                    item.args[2].get("alarm_changed") == (SERIAL, "idx-1")
                    for item in integration.async_dispatcher_send.call_args_list
                )
            else:
                with pytest.raises(HomeAssistantError, match="replaced"):
                    await services.update_alarm(
                        call(alarm_id="idx-1", time=datetime.time(8, 30))
                    )
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.disable_alarm(call(alarm_id=alarm["id"]))
            assert off.await_count == int(during == "retry")
            read.return_value = [successor]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"] == "new-owner"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field", [("Timer", "remainingTime"), ("Reminder", "alarmTime")]
)
@pytest.mark.parametrize("bad_time", [None, "invalid", False, 1e100])
@pytest.mark.parametrize("partial", [True, False])
async def test_bad_notification_time(kind, field, bad_time, partial):
    async with notification_workers() as (services, login, account, alarm, _):
        current = {
            "type": kind,
            "deviceSerialNumber": SERIAL,
            "notificationIndex": "idx-2",
            "status": "ON",
            field: 120000 if kind == "Timer" else 1822222222000,
        }
        account["notifications"][SERIAL][kind] = {"idx-2": current}
        account["notifications"]["process_timestamp"] = NOW
        bad = {**current, field: bad_time}
        if bad_time is None:
            bad.pop(field)
        other = {**current, "deviceSerialNumber": "other", "status": "OFF"}
        account["notifications"]["other"] = {kind: {"idx-2": {**other, "status": "ON"}}}
        rows = [{**alarm, "deviceSerialNumber": None} if partial else alarm, bad, other]
        with patch.object(AlexaAPI, "get_notifications", return_value=rows) as read:
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL][kind]["idx-2"] == current
            assert account["notifications"]["other"][kind]["idx-2"]["status"] == "OFF"
            if kind == "Timer":
                client = MagicMock(
                    unique_id=SERIAL, device_serial_number=SERIAL, assumed_state=False
                )
                client._login = login
                sensor = TimerSensor(client, {}, login.email)
                sensor.hass = services.hass
                with (
                    patch.object(sensor, "_process_raw_notifications"),
                    patch.object(sensor, "schedule_update_ha_state"),
                ):
                    await sensor.async_update()
                assert sensor._timestamp == NOW
                assert sensor._n_dict["idx-2"]["remainingTime"] == 120000
            read.return_value = [alarm, {**current, "status": "OFF"}]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert account["notifications"][SERIAL][kind]["idx-2"]["status"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["enable_alarm", "skip_next_alarm", "disable_alarm"]
)
@pytest.mark.parametrize("prior", [True, False])
async def test_partial_successor_then_cached_predecessor(command, prior):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="ON")
        old = {**alarm, "version": "44"}
        old.pop("id")
        successor = {**alarm, "id": "new-owner", "version": "1"}
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, command, return_value=True) as send,
        ):

            async def refresh(rows):
                read.return_value = rows
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]

            if prior:
                await refresh([old])
            await refresh([None, successor])
            for rows in (
                None,
                [alarm.copy()],
                [old],
                [{**alarm, "version": "44" if prior else "42"}],
            ):
                if rows:
                    await refresh(rows)
                with pytest.raises(HomeAssistantError, match="ID|refresh"):
                    await getattr(services, command)(
                        call(
                            alarm_id=(
                                alarm["id"] if command == "disable_alarm" else "idx-1"
                            )
                        )
                    )
                send.assert_not_awaited()
            await refresh([successor])
            assert (
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"] == "new-owner"
            )
            assert (SERIAL, "idx-1") not in account["unverified_alarm_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["Timer", "Reminder", "MusicAlarm", "valid"])
@pytest.mark.parametrize("operation", ["new", "skip", "enable"])
async def test_independent_alarm_refresh(kind, operation):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42")
        bad = {
            "type": kind,
            "deviceSerialNumber": "other" if kind != "MusicAlarm" else None,
            "notificationIndex": "other-idx",
            "status": "ON",
        }
        target = {**alarm, "originalTime": "08:30:00.000", "version": "44"}
        if operation == "new":
            target.update(id="new-alarm", notificationIndex="new-idx")
        with (
            patch.object(
                AlexaAPI,
                "get_notifications",
                return_value=([bad] if kind != "valid" else []) + [target],
            ),
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
            patch.object(AlexaAPI, "skip_next_alarm", return_value=True) as skip,
        ):
            if operation != "new":
                assert await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            integration.async_dispatcher_send.reset_mock()
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            cached = account["notifications"][SERIAL]["Alarm"]
            if operation == "new":
                assert cached["new-idx"]["id"] == "new-alarm"
                assert any(
                    item.args[2].get("notifications_refreshed")
                    for item in integration.async_dispatcher_send.call_args_list
                )
                assert ("idx-1" in cached) == (kind == "MusicAlarm")
            elif operation == "skip":
                assert await services.skip_next_alarm(call(alarm_id="idx-1"))
                skip.assert_awaited_once_with(login, "idx-1")
            else:
                assert await services.enable_alarm(call(alarm_id="idx-1"))
                assert enable.await_args.args[2].endswith("T08:30:00")
                assert enable.await_args.args[3] == "MUSIC-" + alarm["musicAlarmId"]
            assert (SERIAL in account["notifications_pending"]) == (
                kind == "MusicAlarm"
            )
            assert account["alarm_list_incomplete"] == (kind == "MusicAlarm")


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", ["1", None, "bad"])
async def test_successor_version_before_enable(stale):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        successor = {
            **alarm,
            "id": "new-owner",
            "version": "5",
            "originalTime": "08:30:00.000",
            "musicAlarmId": "00000000-0000-4000-8000-000000000003",
        }
        older = {**alarm, "id": "new-owner", "version": stale}
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            for rows in ([None, successor], [None, older], [older], [successor]):
                read.return_value = rows
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                if rows == [successor]:
                    assert await services.enable_alarm(call(alarm_id="idx-1"))
                    assert enable.await_args.args[2].endswith("T08:30:00")
                    assert (
                        enable.await_args.args[3]
                        == "MUSIC-" + successor["musicAlarmId"]
                    )
                else:
                    with pytest.raises(HomeAssistantError, match="ID|refresh"):
                        await services.enable_alarm(call(alarm_id="idx-1"))
                    enable.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "invalid", "omitted", "reminder"])
async def test_unusable_sibling_keeps_last_observation(kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF" if kind == "omitted" else "ON")
        switch = AlarmSwitch(
            account,
            MagicMock(
                unique_id=SERIAL,
                device_serial_number=SERIAL,
                available=True,
                entity_id=ENTITY_ID,
            ),
            "idx-1",
        )
        switch.hass = services.hass
        services.hass.services.async_call = AsyncMock()
        switch.schedule_update_ha_state = MagicMock()
        switch.async_write_ha_state = MagicMock()
        if kind == "omitted":
            await switch.async_turn_on()
        reminder = {
            "type": "Reminder",
            "deviceSerialNumber": SERIAL,
            "notificationIndex": "rem",
            "alarmTime": 1822222222000,
            "status": "ON",
        }
        account["notifications"][SERIAL]["Reminder"] = {"rem": reminder}
        bad = {**alarm, "status": "invalid"}
        if kind == "missing":
            bad.pop("status")
        if kind == "reminder":
            bad = {**reminder, "rRuleData": "invalid"}
        rows = [{**alarm, "deviceSerialNumber": None}] + (
            [bad] if kind != "omitted" else []
        )
        integration.async_dispatcher_send.reset_mock()
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=rows) as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            for item in integration.async_dispatcher_send.call_args_list:
                switch._handle_event(item.args[2])
            if kind == "reminder":
                assert account["notifications"][SERIAL]["Reminder"]["rem"] == reminder
            else:
                assert switch.is_on
                assert not switch.available
                with pytest.raises(HomeAssistantError, match="ID"):
                    await services.disable_alarm(call(alarm_id=alarm["id"]))
                off.assert_not_awaited()
                read.return_value = [alarm.copy()]
                account["schedule_notifications_refresh"](
                    services.hass, login.email, SERIAL, "push"
                )
                await account["notifications_refresh_task"]
                switch._handle_event(
                    integration.async_dispatcher_send.call_args.args[2]
                )
                assert switch.available
                assert switch.is_on == (alarm["status"] == "ON")


@pytest.mark.asyncio
async def test_next_edit_after_partial_confirmation():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42")
        del services._verify_alarm
        bad = {**alarm, "deviceSerialNumber": None}
        with (
            patch.object(
                AlexaAPI, "get_notifications", return_value=[alarm.copy()]
            ) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as put,
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            read.return_value = [
                bad,
                {**alarm, "originalTime": "08:30:00.000", "version": "44"},
            ]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(9, 30))
            )
            assert put.await_count == 2
            assert put.await_args.args[2].endswith("T09:30:00")


@pytest.mark.asyncio
async def test_partial_omission_of_index_only_alarm():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.pop("id")
        with (
            patch.object(AlexaAPI, "get_notifications", return_value=[None]) as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            with pytest.raises(HomeAssistantError, match="ID"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            read.return_value = [alarm.copy()]
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )
            await account["notifications_refresh_task"]
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_awaited_once()


async def refresh_alarm_rows(services, login, account, read, rows):
    read.return_value = rows
    account["schedule_notifications_refresh"](
        services.hass, login.email, SERIAL, "push"
    )
    await account["notifications_refresh_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [True, False])
async def test_intervening_successor(repeat):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        b = {**alarm, "id": "B", "version": "5", "originalTime": "08:30:00.000"}
        c = {**alarm, "id": "C", "version": "2"}
        stale = {**alarm, "id": "B", "version": "1"}
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            for row in ([b, c, stale] if repeat else [b, c]):
                await refresh_alarm_rows(services, login, account, read, [None, row])
            await refresh_alarm_rows(services, login, account, read, [stale])
            with pytest.raises(HomeAssistantError):
                await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            await refresh_alarm_rows(services, login, account, read, [b])
            assert await services.enable_alarm(call(alarm_id="B"))
            assert enable.await_args.args[2].endswith("T08:30:00")


@pytest.mark.asyncio
async def test_deleted_predecessor_not_revived():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42")
        b = {**alarm, "id": "B", "version": "5", "originalTime": "08:30:00.000"}

        async def delete(*args):
            await refresh_alarm_rows(services, login, account, read, [None, b])
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "delete_notification", side_effect=delete),
        ):
            assert await services.delete_alarm(call(alarm_id=alarm["id"]))
            for _ in range(2):
                await refresh_alarm_rows(
                    services,
                    login,
                    account,
                    read,
                    [{**b, "version": "1", "originalTime": "06:30:00.000"}],
                )
                assert (await services.list_alarms(call()))["count"] == 0
            await refresh_alarm_rows(services, login, account, read, [b])
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["id"] == "B"


@pytest.mark.asyncio
async def test_confirmed_schedule_after_partial_omission():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        new = {**alarm, "version": "46", "originalTime": "08:30:00.000"}
        row = new.copy()
        row.pop("id")
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            for rows in ([row], [None], [{**alarm, "version": "46"}]):
                await refresh_alarm_rows(services, login, account, read, rows)
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-1"]["originalTime"]
                    == new["originalTime"]
                )
                if rows != [row]:
                    with pytest.raises(HomeAssistantError):
                        await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            await refresh_alarm_rows(services, login, account, read, [new])
            assert await services.enable_alarm(call(alarm_id=alarm["id"]))
            assert enable.await_args.args[2].endswith("T08:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", ["other-id", None])
@pytest.mark.parametrize("kind", ["Alarm", "MusicAlarm"])
async def test_preflight_conflict(reverse, other, kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        del services._verify_alarm
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as put,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            await refresh_alarm_rows(
                services, login, account, read, [None, alarm.copy()]
            )
            read.return_value = [alarm.copy(), {**alarm, "id": other, "type": kind}]
            if reverse:
                read.return_value.reverse()
            with pytest.raises(HomeAssistantError, match="changed|ID"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
            put.assert_not_awaited()
            off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        "confirmed",
        "throttled",
        "conflict",
        "missing",
        "replaced",
        "offline",
        "old",
        "bad_status",
    ],
)
async def test_restore_recheck(result):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        fresh = {
            **alarm,
            "status": "ON",
            "version": "44",
            "originalTime": "08:30:00.000",
        }

        async def update(*args):
            broken = {**alarm, "id": "successor", "version": "1", "status": None}
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [broken if result == "bad_status" else None],
            )
            values = {
                "bad_status": [[fresh]],
                "confirmed": [[fresh]],
                "throttled": [None, [fresh]],
                "conflict": [[fresh, {**fresh, "id": "other"}]],
                "missing": [[]],
                "replaced": [[{**fresh, "id": "other"}]],
                "offline": [AlexapyConnectionError("offline")],
                "old": [[alarm.copy()]],
            }
            read.side_effect = values[result]
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=update),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
            patch(
                "custom_components.alexa_media.services._NOTIFICATION_COOLDOWN_SECONDS",
                0,
            ),
        ):
            action = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if result in ("confirmed", "throttled"):
                assert await action
                off.assert_awaited_once_with(login, "idx-1")
            else:
                with pytest.raises(HomeAssistantError, match="may be enabled"):
                    await action
                off.assert_not_awaited()
                services.hass.bus.async_fire.assert_any_call(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
                )


@pytest.mark.asyncio
async def test_verified_successor_with_unroutable_sibling():
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        b = {**alarm, "id": "B", "version": "5", "originalTime": "08:30:00.000"}
        bad = {
            **alarm,
            "id": "unrelated",
            "notificationIndex": "idx-2",
            "deviceSerialNumber": None,
        }
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            await refresh_alarm_rows(services, login, account, read, [bad, b])
            with pytest.raises(HomeAssistantError):
                await services.enable_alarm(call(alarm_id=alarm["id"]))
            enable.assert_not_awaited()
            assert await services.enable_alarm(call(alarm_id="B"))
            assert enable.await_args.args[2].endswith("T08:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["replace", "timeout", "delete", "retry", "lost"])
async def test_restore_recheck_race(event):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        fresh = {
            **alarm,
            "status": "ON",
            "version": "44",
            "originalTime": "08:30:00.000",
        }

        async def verify(*args):
            if event == "timeout":
                await asyncio.Event().wait()
            if event == "delete":
                read.side_effect = None
                await refresh_alarm_rows(services, login, account, read, [])
                assert account["alarm_writes"][(SERIAL, "idx-1")]["missing"]
            elif event == "replace":
                read.side_effect = None
                await refresh_alarm_rows(
                    services, login, account, read, [{**fresh, "id": "B"}]
                )
            return [fresh]

        async def update(*args):
            await refresh_alarm_rows(services, login, account, read, [None])
            read.side_effect = verify
            if event == "lost":
                raise AlexapyConnectionError("offline")
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=update),
            patch.object(
                AlexaAPI,
                "disable_alarm",
                side_effect=[False, True] if event == "retry" else [True],
            ) as off,
            patch(
                "custom_components.alexa_media.services._CANCEL_ATTEMPT_SECONDS",
                0.1 if event == "timeout" else 60,
            ),
            patch("custom_components.alexa_media.services._CANCEL_RETRY_SECONDS", 0),
        ):
            action = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if event == "retry":
                assert await action
                assert off.await_count == 2
            else:
                with pytest.raises(
                    HomeAssistantError,
                    match={
                        "delete": "may be enabled",
                        "replace": "replaced",
                        "timeout": "may be enabled",
                    }.get(event),
                ):
                    await action
                if event == "lost":
                    off.assert_awaited_once_with(login, "idx-1")
                else:
                    off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("prior", [True, False])
async def test_conflicting_refresh_rows(reverse, prior):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        b = {**alarm, "id": "B", "version": "5", "originalTime": "08:30:00.000"}
        other = {**alarm, "id": "other", "notificationIndex": "idx-2"}
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            if prior:
                await refresh_alarm_rows(services, login, account, read, [None, b])
            rows = [alarm.copy(), b, other]
            await refresh_alarm_rows(
                services, login, account, read, rows[::-1] if reverse else rows
            )
            assert account["notifications"][SERIAL]["Alarm"]["idx-2"]["id"] == "other"
            with pytest.raises(HomeAssistantError):
                await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            await refresh_alarm_rows(services, login, account, read, [b])
            assert await services.enable_alarm(call(alarm_id="B"))
            assert enable.await_args.args[2].endswith("T08:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity,version,change,allowed",
    [
        (True, "46", False, False),
        (1.0, "46", False, False),
        (1, "44", False, False),
        (1, "46", False, True),
        (1, "47", True, True),
        (1, "46", "newer", False),
        (1, "46", "same_version", False),
        (1, "46", "reconfirmed", True),
    ],
)
async def test_recheck_latest_observation(identity, version, change, allowed):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(id=1, status="OFF", version="42")
        other = {**alarm, "id": "other", "notificationIndex": "idx-2", "status": "ON"}
        observed = {**alarm, "status": "ON", "version": "46"}
        observed.pop("id")

        async def verify(*args):
            if change in ("same_version", "reconfirmed"):
                read.side_effect = None
                await refresh_alarm_rows(
                    services, login, account, read, [observed.copy(), other]
                )
                read.side_effect = AsyncMock(
                    return_value=(
                        [{**alarm, "status": "ON", "version": "46"}]
                        if change == "reconfirmed"
                        else []
                    )
                )
            elif change == "newer":
                read.side_effect = None
                await refresh_alarm_rows(
                    services,
                    login,
                    account,
                    read,
                    [{**observed, "version": "48"}, other],
                )
            elif change:
                account["publish_alarm_cancellations"](
                    [{**other, "status": "OFF", "version": "44"}], set()
                )
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"]
                    == "OFF"
                )
            return [
                {
                    **alarm,
                    "id": identity,
                    "version": version,
                    "status": "ON",
                    "originalTime": "08:30:00.000",
                }
            ]

        async def edit(*args):
            await refresh_alarm_rows(services, login, account, read, [observed, other])
            await refresh_alarm_rows(services, login, account, read, [None, other])
            assert account["unverified_alarm_ids"][(SERIAL, "idx-1")] == (1, 46)
            read.side_effect = verify
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            action = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if allowed:
                assert await action
                if change == "reconfirmed":
                    read.side_effect.assert_awaited_once()
                off.assert_awaited_once_with(login, "idx-1")
            else:
                with pytest.raises(HomeAssistantError, match="may be enabled"):
                    await action
                off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", [SERIAL, "other"])
async def test_conflicting_preflight(reverse, other):
    """A second edit sees a slot collision before the first read returns."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        second = {
            **alarm,
            "deviceSerialNumber": other,
            "notificationIndex": "idx-2",
            "id": "second",
        }
        account["notifications"].setdefault(other, {"Alarm": {}})["Alarm"][
            "idx-2"
        ] = second
        devices = account["devices"]["media_player"]
        devices[other] = devices[SERIAL].copy()
        services._resolve_device.side_effect = lambda entity: (
            login,
            SERIAL if entity == ENTITY_ID else other,
            DEVICE_TYPE,
        )
        switch = AlarmSwitch(
            account, MagicMock(device_serial_number=SERIAL, available=True), "idx-1"
        )
        switch._pending = False
        switch.schedule_update_ha_state = MagicMock()
        integration.async_dispatcher_send.side_effect = (
            lambda _, signal, event: switch._handle_event(event)
        )
        assert switch.available
        del services._verify_alarm

        async def read(*args):
            if fetch.await_count == 1:
                assert await services.update_alarm(
                    call(
                        entity_id="media_player.other",
                        alarm_id="idx-2",
                        time=datetime.time(9, 30),
                    )
                )
                assert not switch.available
                switch.schedule_update_ha_state.assert_called_once()
                assert switch._pending is False
                return [alarm.copy()]
            rows = [alarm.copy(), {**alarm, "id": "B"}]
            return [second, *(rows[::-1] if reverse else rows)]

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=read) as fetch,
            patch.object(AlexaAPI, "update_alarm", return_value=True) as put,
        ):
            with pytest.raises(HomeAssistantError, match="changed"):
                await services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
        put.assert_awaited_once()
        assert put.await_args.args[1] == "idx-2"
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("observed,stale", [("44", "43"), ("42", "42")])
async def test_conflicting_cached_version(reverse, observed, stale):
    """Require both the highest observed version and progress past the cache."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        fresh = {**alarm, "version": "44", "originalTime": "08:30:00.000"}
        rows = [
            fresh if observed == "44" else alarm.copy(),
            {**alarm, "id": "B", "version": "5"},
        ]
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", return_value=True) as enable,
        ):
            await refresh_alarm_rows(
                services, login, account, read, rows[::-1] if reverse else rows
            )
            await refresh_alarm_rows(
                services, login, account, read, [{**alarm, "version": stale}]
            )
            with pytest.raises(HomeAssistantError):
                await services.enable_alarm(call(alarm_id="idx-1"))
            enable.assert_not_awaited()
            await refresh_alarm_rows(services, login, account, read, [fresh])
            assert await services.enable_alarm(call(alarm_id=alarm["id"]))
            assert enable.await_args.args[2].endswith("T08:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("push", ["pending", "during", "fetching"])
@pytest.mark.parametrize(
    "conflict", ["both", "new", "none", "deleted", "idless", "old", "unresolved"]
)
async def test_pending_preflight_restore(push, conflict):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        second = {
            **alarm,
            "deviceSerialNumber": "other",
            "notificationIndex": "idx-2",
            "id": "second",
            "status": "ON",
        }
        account["notifications"]["other"] = {"Alarm": {"idx-2": second}}
        devices = account["devices"]["media_player"]
        devices["other"] = devices[SERIAL].copy()
        services._resolve_device.side_effect = lambda entity: (
            login,
            SERIAL if entity == ENTITY_ID else "other",
            DEVICE_TYPE,
        )
        del services._verify_alarm

        def schedule():
            account["schedule_notifications_refresh"](
                services.hass, login.email, SERIAL, "push"
            )

        async def read(*args):
            if fetch.await_count == 1:
                return [alarm.copy(), second]
            if fetch.await_count > 2:
                return (
                    []
                    if conflict == "unresolved"
                    else [
                        {
                            **alarm,
                            "status": "ON",
                            "version": "44" if conflict == "old" else "45",
                            "originalTime": "08:30:00.000",
                        }
                    ]
                )
            if push == "during":
                schedule()
            if conflict in ("idless", "old", "unresolved"):
                return [second, {**alarm, "id": None, "version": "45", "status": "ON"}]
            if conflict == "deleted":
                account.setdefault("deleted_alarms", {})[(SERIAL, "B")] = None
            rows = [second]
            if conflict != "new":
                rows.append({**alarm, "status": "ON", "version": "43"})
            if conflict != "none":
                rows.append({**alarm, "id": "B"})
            return rows

        async def edit(login_obj, index, *args):
            if index == "idx-1":
                if push == "pending":
                    schedule()
                elif push == "fetching":
                    account["notifications_fetching"] = {SERIAL}
                assert await services.update_alarm(
                    call(
                        entity_id="media_player.other",
                        alarm_id="idx-2",
                        time=datetime.time(9, 30),
                    )
                )
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=read) as fetch,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            account["notifications_refresh_task"] = asyncio.current_task()
            action = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if conflict in ("none", "deleted", "idless"):
                assert await action
                assert fetch.await_count == 2 + int(conflict == "idless")
                off.assert_awaited_once_with(login, "idx-1")
            else:
                with pytest.raises(HomeAssistantError, match="may be enabled"):
                    await action
                off.assert_not_awaited()
                services.hass.bus.async_fire.assert_any_call(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("returns", [True, False])
@pytest.mark.parametrize("delayed", [True, False])
@pytest.mark.parametrize("expired", [True, False])
async def test_omitted_alarm_tracker(returns, delayed, expired):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(
            version="42", date_time=alarm["date_time"].replace(tzinfo=datetime.UTC)
        )
        client = MagicMock(
            unique_id=SERIAL,
            device_serial_number=SERIAL,
            assumed_state=False,
            _login=login,
            _timezone="UTC",
        )
        sensor = AlarmSensor(client, {}, login.email)
        sensor.hass = services.hass
        sensor.entity_id = "sensor.echo_next_alarm"
        sensor._attr_name = "Echo next alarm"
        second = {
            **alarm,
            "id": "second",
            "notificationIndex": "idx-2",
            "originalTime": "09:30:00.000",
            "date_time": alarm["date_time"] + datetime.timedelta(hours=3),
        }
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(sensor, "schedule_update_ha_state"),
            patch(
                "custom_components.alexa_media.sensor.async_track_point_in_utc_time"
            ) as track,
        ):
            track.side_effect = lambda *_: MagicMock()
            await sensor.async_update()
            cancel_first = sensor._tracker
            _, trigger, when = track.call_args.args
            await refresh_alarm_rows(
                services, login, account, read, [None, second.copy()]
            )
            assert (SERIAL, "idx-1") in account["omitted_alarm_keys"]
            services.hass.bus.async_fire.reset_mock()
            if expired:
                trigger(when)
                services.hass.bus.async_fire.assert_not_called()
            if not delayed:
                await sensor.async_update()
                assert sensor._next["id"] == "second"
                if expired:
                    cancel_first.assert_not_called()
                else:
                    cancel_first.assert_called_once()
            returned = alarm.copy()
            if expired:
                returned.update(
                    originalDate="2026-10-22",
                    date_time=alarm["date_time"] + datetime.timedelta(days=1),
                    version="43",
                )
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [returned, second.copy()] if returns else [second.copy()],
            )
            # A separate dismissal event may accompany a recurrence advance.
            services.hass.bus.async_fire.reset_mock()
            if not expired and not returns:
                trigger(when)
                services.hass.bus.async_fire.assert_not_called()
            await sensor.async_update()
            assert sensor._next["id"] == (
                alarm["id"] if returns and not expired else "second"
            )
            _, actual, deadline = track.call_args.args
            if expired or not returns or not delayed:
                assert actual is not trigger
                if not expired and returns:
                    trigger(when)
                    services.hass.bus.async_fire.assert_not_called()
            actual(deadline)
            services.hass.bus.async_fire.assert_called_once()
            assert (
                services.hass.bus.async_fire.call_args.kwargs["event_data"]["event"][1][
                    "id"
                ]
                == sensor._next["id"]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["full", "partial", "missing"])
async def test_replaced_active_put(change):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"

        async def edit(*args):
            rows = (
                []
                if change == "missing"
                else [{**alarm, "id": "replacement", "version": "1"}]
            )
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [None, *rows] if change == "partial" else rows,
            )
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm") as off,
            pytest.raises(HomeAssistantError, match="Alexa app"),
        ):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
        off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field", [("Timer", "remainingTime"), ("Reminder", "alarmTime")]
)
@pytest.mark.parametrize(
    "bad", [None, {}, {"type": None}, {"type": "Alarm"}, {"type": "MusicAlarm"}]
)
async def test_superseded_notification_groups(kind, field, bad):
    async with notification_workers() as (services, login, account, alarm, _):
        first = {
            "type": kind,
            "notificationIndex": "t1",
            "deviceSerialNumber": "other",
            "status": "ON",
            field: 30000 if kind == "Timer" else 1822222222000,
        }
        second = {**first, "notificationIndex": "t2", field: first[field] - 10000}
        prior = {"t1": first, "t2": second}
        account["notifications"]["other"] = {kind: prior, "timer_timestamp": NOW}
        observed = []
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if read.await_count == 1:
                schedule(services.hass, login.email, SERIAL, "push")
                return [first.copy(), bad]
            observed.append(account["notifications"]["other"].copy())
            return [alarm.copy(), first, second]

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
        assert read.await_count == 2
        if bad and bad.get("type") in ("Alarm", "MusicAlarm"):
            assert observed[0][kind] == {"t1": first}
        else:
            assert observed[0][kind] == prior
            assert observed[0]["timer_timestamp"] == NOW
        assert account["notifications"]["other"][kind] == prior


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["replace", "partial", "unchanged", "missing", "idless", "omitted"]
)
@pytest.mark.parametrize("retry", [True, False])
async def test_final_off_replacement(change, retry):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")

        async def cancel(*args):
            if retry and off.await_count == 1:
                return False
            successor = {**alarm, "id": "new-owner", "version": "1", "status": "ON"}
            rows = {
                "replace": [successor],
                "partial": [None, successor],
                "unchanged": [alarm.copy()],
                "idless": [{**alarm, "id": None, "version": "45", "status": "ON"}],
                "omitted": [None],
                "missing": [],
            }
            await refresh_alarm_rows(services, login, account, read, rows[change])
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", side_effect=cancel) as off,
            patch("custom_components.alexa_media.services._CANCEL_RETRY_SECONDS", 0),
            patch.object(
                services, "_publish_alarm_off", wraps=services._publish_alarm_off
            ) as publish,
        ):
            action = services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
            if change == "unchanged":
                assert await action
                publish.assert_called_once()
            else:
                with pytest.raises(HomeAssistantError, match="Alexa app"):
                    await action
                publish.assert_not_called()
                services.hass.bus.async_fire.assert_any_call(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": ENTITY_ID, "alarm_id": "idx-1"},
                )
            assert off.await_count == 1 + int(retry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field", [("Timer", "remainingTime"), ("Reminder", "alarmTime")]
)
@pytest.mark.parametrize(
    "mode", ["removed", "off", "excluded", "unknown", "bad_serial", "alarm_refresh"]
)
async def test_superseded_last_timer(kind, field, mode):
    async with notification_workers() as (services, login, account, alarm, _):
        timer = {
            "type": kind,
            "id": "tea",
            "notificationIndex": "t1",
            "deviceSerialNumber": "other",
            "status": "ON",
            field: 30000 if kind == "Timer" else 1822222222000,
        }
        account["notifications"]["other"] = {
            kind: {"t1": timer},
            "timer_timestamp": NOW,
        }
        schedule = account["schedule_notifications_refresh"]
        observed = []

        async def fetch(*args):
            if read.await_count == 1:
                schedule(
                    services.hass,
                    login.email,
                    "other" if mode in ("excluded", "alarm_refresh") else SERIAL,
                    "update_alarm" if mode == "alarm_refresh" else "push",
                )
                if mode == "unknown":
                    return [None]
                if mode == "bad_serial":
                    return [{**timer, "deviceSerialNumber": 123}]
                if mode == "off":
                    return [
                        {**timer, "status": "OFF"},
                        {"type": "Reminder", "deviceSerialNumber": None},
                    ]
                return [alarm.copy()]
            observed.append(account["notifications"].get("other", {}).get(kind, {}))
            return [alarm.copy(), timer]

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            schedule(services.hass, login.email, SERIAL, "push")
            await account["notifications_refresh_task"]
        assert read.await_count == 2
        if mode in ("removed", "alarm_refresh"):
            assert not observed[0]
        else:
            assert observed[0]["t1"]["status"] == ("OFF" if mode == "off" else "ON")
        assert account["notifications"]["other"][kind]["t1"]["status"] == "ON"


@pytest.mark.asyncio
@pytest.mark.parametrize("relogin", [True, False])
@pytest.mark.parametrize(
    "kind", ["Alarm", "MusicAlarm", "Timer", "Reminder", None, "unknown"]
)
@pytest.mark.parametrize("removed", [True, False])
async def test_push_during_notification_read(relogin, kind, removed):
    async with notification_workers() as (services, login, account, alarm, _):
        timer = {
            "id": "tea",
            "type": "Timer",
            "remainingTime": 30000,
            "deviceSerialNumber": SERIAL,
            "notificationIndex": "t1",
            "status": "ON",
        }
        reminder = {
            **timer,
            "id": "rem",
            "type": "Reminder",
            "notificationIndex": "r1",
            "alarmTime": 1822222222000,
        }
        alarm["version"] = "42"
        device = account["notifications"][SERIAL]
        if removed:
            device.update(
                Timer={"t1": timer}, Reminder={"r1": reminder}, timer_timestamp=NOW
            )
        observed = []

        async def fetch(*args):
            if read.await_count == 1:
                if relogin:
                    entry = MagicMock(
                        data={"email": login.email, "url": login.url}, options={}
                    )
                    with patch.object(integration, "AlexaMediaCoordinator", MagicMock):
                        await integration.setup_alexa(services.hass, entry, login)
                handler = integration.HTTP2EchoClient.call_args.kwargs["msg_callback"]
                payload = {"dopplerId": {"deviceSerialNumber": SERIAL}}
                if kind is not None:
                    payload["notificationType"] = kind
                update = {
                    "resourceMetadata": json.dumps(
                        {
                            "command": "PUSH_NOTIFICATION_CHANGE",
                            "payload": json.dumps(payload),
                        }
                    )
                }
                with patch.object(
                    integration, "_existing_serials", return_value=[SERIAL]
                ):
                    await handler(
                        {"directive": {"payload": {"renderingUpdates": [update]}}}
                    )
                off = {**alarm, "status": "OFF", "version": "44"}
                return [off] if removed else [off, timer, reminder]
            observed.append(account["notifications"][SERIAL].copy())
            return [alarm.copy()]

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            account["schedule_notifications_refresh"](
                services.hass, login.email, "other", "update_alarm"
            )
            await account["notifications_refresh_task"]
        assert read.await_count == 2
        assert observed[0]["Alarm"]["idx-1"]["status"] == (
            "OFF" if kind in ("Timer", "Reminder") else "ON"
        )
        for group in ("Timer", "Reminder"):
            independent = (
                kind in ("Alarm", "MusicAlarm", "Timer", "Reminder") and kind != group
            )
            assert bool(observed[0].get(group)) == (
                not removed if independent else removed
            )
        assert not account.get("notification_reads")


@pytest.mark.asyncio
@pytest.mark.parametrize("identified", [True, False])
@pytest.mark.parametrize("returned", ["same", "index_only", "other"])
async def test_omitted_index_cancellation(identified, returned):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        if not identified:
            alarm.pop("id")
        sibling = {
            **alarm,
            "deviceSerialNumber": None,
            "notificationIndex": "idx-2",
            "id": "other",
        }
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            await refresh_alarm_rows(services, login, account, read, [sibling])
            assert account["notifications"][SERIAL]["Alarm"]["idx-1"] == alarm
            with pytest.raises(HomeAssistantError, match="refresh"):
                await services.disable_alarm(call(alarm_id="idx-1"))
            off.assert_not_awaited()
            fresh = {**alarm, "version": "44"}
            if returned == "index_only":
                fresh.pop("id", None)
            if returned == "other":
                fresh["notificationIndex"] = "idx-2"
            await refresh_alarm_rows(services, login, account, read, [sibling, fresh])
            if returned == "other":
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await services.disable_alarm(call(alarm_id="idx-1"))
                off.assert_not_awaited()
            else:
                assert await services.disable_alarm(call(alarm_id="idx-1"))
                off.assert_awaited_once_with(login, "idx-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "current",
        "identified",
        "stale",
        "conflict",
        "other",
        "bad",
        "later",
        "later_conflict",
        "later_push",
        "later_snapshot",
        "later_pending",
    ],
)
async def test_preflight_index_return(kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        second = {
            **alarm,
            "id": "second",
            "deviceSerialNumber": "other",
            "notificationIndex": "idx-2",
        }
        account["notifications"]["other"] = {"Alarm": {"idx-2": second}}
        account["devices"]["media_player"]["other"] = account["devices"][
            "media_player"
        ][SERIAL].copy()
        services._resolve_device.side_effect = lambda entity: (
            login,
            SERIAL if entity == ENTITY_ID else "other",
            DEVICE_TYPE,
        )
        del services._verify_alarm
        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [{**alarm, "deviceSerialNumber": None}, second.copy()],
            )
            assert (SERIAL, "idx-1") not in account["reported_alarm_keys"]
            row = {**alarm, "version": "41" if kind == "stale" else "44"}
            if kind != "identified":
                row.pop("id")
            if kind == "bad":
                row["version"] = "bad"
            if kind == "other":
                row["notificationIndex"] = "idx-3"
            read.return_value = [second.copy(), row]
            if kind == "conflict":
                read.return_value.append({**alarm, "id": "B"})
            assert await services.update_alarm(
                call(
                    entity_id="media_player.other",
                    alarm_id="idx-2",
                    time=datetime.time(9, 30),
                )
            )
            if kind.startswith("later"):
                assert (SERIAL, "idx-1") in account["reported_alarm_keys"]
                third = {**second, "id": "third", "notificationIndex": "idx-3"}
                account["notifications"]["other"]["Alarm"]["idx-3"] = third
                read.return_value = [third.copy(), {**alarm, "id": "B", "version": "1"}]
                if kind == "later_conflict":
                    read.return_value.append(row)

                async def supersede(*args):
                    if kind == "later_snapshot":
                        assert await services.disable_alarm(
                            call(entity_id="media_player.other", alarm_id="idx-2")
                        )
                        off.reset_mock()
                    elif kind in ("later_pending", "later_push"):
                        account["notifications_refresh_task"] = asyncio.current_task()
                        account["schedule_notifications_refresh"](
                            services.hass,
                            login.email,
                            "other" if kind == "later_pending" else SERIAL,
                            "push",
                        )
                    return read.return_value

                read.side_effect = supersede
                action = services.update_alarm(
                    call(
                        entity_id="media_player.other",
                        alarm_id="idx-3",
                        time=datetime.time(9, 45),
                    )
                )
                if kind == "later_pending":
                    with pytest.raises(HomeAssistantError, match="refresh"):
                        await action
                else:
                    assert await action
            if kind in ("current", "identified"):
                assert await services.disable_alarm(call(alarm_id="idx-1"))
                off.assert_awaited_once_with(login, "idx-1")
            else:
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await services.disable_alarm(call(alarm_id="idx-1"))
                off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["Timer", "Reminder", "Alarm", None])
@pytest.mark.parametrize("next_kind", ["Timer", "Reminder", "MusicAlarm", None])
async def test_queued_typed_push(initial, next_kind):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        schedule = account["schedule_notifications_refresh"]
        observed = []

        async def fetch(*args):
            if read.await_count == 1:
                schedule(
                    services.hass,
                    login.email,
                    SERIAL,
                    "PUSH_NOTIFICATION_CHANGE",
                    notification_type=next_kind,
                )
                return [{**alarm, "version": "44", "status": "OFF"}]
            observed.append(
                account["notifications"][SERIAL]["Alarm"]["idx-1"]["status"]
            )
            return [alarm.copy()]

        with patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read:
            schedule(
                services.hass,
                login.email,
                SERIAL,
                "PUSH_NOTIFICATION_CHANGE",
                notification_type=initial,
            )
            await account["notifications_refresh_task"]
        independent = initial in ("Timer", "Reminder") and next_kind in (
            "Timer",
            "Reminder",
        )
        assert observed == ["OFF" if independent else "ON"]
        assert not account["notifications_pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timing",
    [
        "before",
        "during",
        "after",
        "retry",
        "push",
        "timer",
        "create",
        "create_push",
        "create_before",
    ],
)
async def test_sibling_cancellation_during_write(timing):
    """Keep the other alarm's OFF before a retry and isolate the local write."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        other = {**alarm, "notificationIndex": "idx-2", "id": "second"}
        account["notifications"][SERIAL]["Alarm"]["idx-2"] = other
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, url, **kwargs: schedule(hass, email, **kwargs)
        )
        observed = []

        async def change():
            if timing.startswith("create"):
                assert await services.create_alarm(
                    call(time=datetime.time(9, 30), days=["mon"])
                )
                return
            assert await services.skip_next_alarm(call(alarm_id="idx-1"))

        async def fetch(*args):
            if read.await_count == 1:
                if timing in (
                    "during",
                    "push",
                    "timer",
                    "retry",
                    "create",
                    "create_push",
                ):
                    await change()
                if timing in ("push", "timer", "create_push"):
                    schedule(
                        services.hass,
                        login.email,
                        SERIAL,
                        "push",
                        notification_type="Timer" if timing == "timer" else None,
                    )
                if timing == "retry":
                    return None
            if (read.await_count == 1 and timing != "retry") or (
                read.await_count == 2 and timing == "retry"
            ):
                if timing in ("before", "retry", "create_before"):
                    schedule(services.hass, login.email, "other", "push")
                return [
                    {**other, "status": "OFF", "version": "43"},
                    (
                        alarm.copy()
                        if timing == "after"
                        else {**alarm, "status": "OFF", "version": "43"}
                    ),
                ]
            rows = account["notifications"][SERIAL]["Alarm"]
            observed.append((rows["idx-1"]["status"], rows["idx-2"]["status"]))
            return None

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(AlexaAPI, "create_alarm", return_value=True) as create,
            patch.object(AlexaAPI, "skip_next_alarm", return_value=True) as skip,
        ):
            if timing in ("before", "create_before"):
                await change()
            else:
                schedule(services.hass, login.email, "other", "push")
            await account["notifications_refresh_task"]
            if timing == "after":
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"]
                    == "OFF"
                )
                await change()
                await account["notifications_refresh_task"]
                skip.assert_awaited_once_with(login, "idx-1")
                assert (
                    account["notifications"][SERIAL]["Alarm"]["idx-2"]["status"]
                    == "OFF"
                )
                return
            if timing.startswith("create"):
                create.assert_awaited_once()
                status = "ON" if timing == "create_push" else "OFF"
                assert observed and set(observed) == {(status, status)}
                return
            skip.assert_awaited_once_with(login, "idx-1")
            assert observed and set(observed) == {
                ("ON", "ON" if timing == "push" else "OFF")
            }


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["local", "device", "global", "unchanged"])
async def test_superseded_worker_before_restore(scope):
    """The worker observes a reused index before the shielded OFF starts."""
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")
        del services._verify_alarm
        schedule = account["schedule_notifications_refresh"]
        services._functions["schedule_notifications_refresh"] = (
            lambda hass, email, url, **kwargs: schedule(hass, email, **kwargs)
        )
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def fetch(*args):
            if read.await_count == 1:
                return [alarm.copy()]
            if read.await_count == 2:
                waiting.set()
                await release.wait()
                return [
                    {
                        **alarm,
                        "id": alarm["id"] if scope == "unchanged" else "new",
                        "version": "43",
                        "status": "ON",
                    }
                ]
            return None

        async def edit(*args):
            schedule(services.hass, login.email, "other", "push")
            await asyncio.wait_for(waiting.wait(), timeout=2)
            if scope in ("device", "global"):
                schedule(
                    services.hass,
                    login.email,
                    SERIAL if scope == "device" else None,
                    "push",
                )
            release.set()
            return True

        with (
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(AlexaAPI, "update_alarm", side_effect=edit),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            try:
                action = services.update_alarm(
                    call(alarm_id="idx-1", time=datetime.time(8, 30))
                )
                if scope == "unchanged":
                    assert await action
                    off.assert_awaited_once_with(login, "idx-1")
                else:
                    with pytest.raises(HomeAssistantError, match="may be enabled"):
                        await action
                    off.assert_not_awaited()
                    with pytest.raises(HomeAssistantError, match="refresh"):
                        await services.disable_alarm(call(alarm_id="idx-1"))
                    off.assert_not_awaited()
            finally:
                release.set()
                if account.get("notifications_refresh_task"):
                    await account["notifications_refresh_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["disable_alarm", "enable_alarm", "skip_next_alarm"])
async def test_replacement_during_index_command(method):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF" if method == "enable_alarm" else "ON")

        async def change(*args):
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [None, {**alarm, "id": "successor", "version": "1"}],
            )
            return True

        with (
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, method, side_effect=change),
            patch.object(
                services, "_publish_alarm_off", wraps=services._publish_alarm_off
            ) as publish,
        ):
            with pytest.raises(HomeAssistantError, match="Alexa app"):
                await getattr(services, method)(call(alarm_id="idx-1"))
            publish.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [True, False])
async def test_corrected_index_after_compensation(duplicate):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm.update(version="42", status="OFF")

        async def overlap(*args):
            assert await services.disable_alarm(call(alarm_id="idx-1"))
            return True

        corrected = {
            **alarm,
            "id": None,
            "version": "48",
            "originalTime": "09:15:00.000",
        }
        with (
            patch(
                "custom_components.alexa_media.services.monotonic", return_value=1000
            ) as clock,
            patch.object(AlexaAPI, "get_notifications") as read,
            patch.object(AlexaAPI, "enable_alarm", side_effect=overlap) as enable,
            patch.object(AlexaAPI, "disable_alarm", return_value=True),
        ):
            with pytest.raises(HomeAssistantError, match="superseded"):
                await services.enable_alarm(call(alarm_id="idx-1"))
            if duplicate:
                clock.return_value += 301
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [corrected.copy()] * (2 if duplicate else 1),
            )
            assert account["unsettled_edits"]
            clock.return_value += 301
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [corrected.copy() for _ in range(2 if duplicate else 1)],
            )
            assert not account["unsettled_edits"]
            enable.side_effect = None
            enable.return_value = True
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            assert enable.await_args.args[2].endswith("T09:15:00")
            assert enable.await_args.args[3] == "MUSIC-" + alarm["musicAlarmId"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        "refresh",
        "conflict",
        "local",
        "same",
        "omitted",
        "last",
        "repeat",
        "dismissed",
        "older_refresh",
        "new_occupant",
    ],
)
async def test_ordered_alarm_evidence(first):
    """Only newer provider evidence for this index may supersede an earlier read."""
    async with notification_workers() as (services, login, account, alarm, _):
        del services._verify_alarm
        alarm["version"] = "42"
        second = {
            **alarm,
            "deviceSerialNumber": "other",
            "notificationIndex": "idx-2",
            "id": "second",
        }
        account["notifications"]["other"] = {"Alarm": {"idx-2": second}}
        devices = account["devices"]["media_player"]
        devices["other"] = devices[SERIAL].copy()
        services._resolve_device.side_effect = lambda entity: (
            login,
            SERIAL if entity == ENTITY_ID else "other",
            DEVICE_TYPE,
        )
        updated = {**alarm, "version": "42" if first == "same" else "44"}
        newer = first in ("refresh", "same", "omitted", "dismissed")
        started = asyncio.Event()
        release = asyncio.Event()
        if first == "new_occupant":
            updated["id"] = "intermediate"
        if first == "dismissed":
            updated = {**alarm, "version": "43", "status": "OFF"}
            for field in ("originalTime", "originalDate", "date_time"):
                updated.pop(field, None)
            services.hass.bus.async_fire.reset_mock()
        schedule = account["schedule_notifications_refresh"]

        async def fetch(*args):
            if first in ("older_refresh", "new_occupant"):
                if read.await_count == 1:
                    started.set()
                    await release.wait()
                    return [updated, second]
                release.set()
                await account["notifications_refresh_task"]
                return [second, {**alarm, "id": "B", "version": "1"}]
            if read.await_count == 1 and first in ("conflict", "last", "repeat"):
                await edit()
                return [updated, second]
            if first == "repeat" and read.await_count == 3:
                await edit()
                return [updated, second]
            if read.await_count == 1 and newer:
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
                if first == "omitted":
                    schedule(services.hass, login.email, SERIAL, "push")
                    await account["notifications_refresh_task"]
            elif read.await_count == 1 and first == "local":
                await services.disable_alarm(call(alarm_id="idx-1"))
            elif read.await_count > 1 and first not in ("conflict", "last", "repeat"):
                if first == "omitted" and read.await_count == 3:
                    return [None, second]
                return [updated, second]
            elif first == "last" and read.await_count > 2:
                return [updated, second]
            elif read.await_count > 2 and first != "repeat":
                return None
            return [second, {**alarm, "id": "B", "version": "1"}]

        async def edit():
            if first in ("last", "repeat"):
                with pytest.raises(HomeAssistantError, match="five minutes"):
                    await services.update_alarm(
                        call(
                            entity_id="media_player.other",
                            alarm_id="idx-2",
                            time=(NOW + datetime.timedelta(minutes=1)).time(),
                        )
                    )
                return
            assert await services.update_alarm(
                call(
                    entity_id="media_player.other",
                    alarm_id="idx-2",
                    time=datetime.time(9, 30),
                )
            )

        with (
            patch.object(
                integration,
                "NOTIFY_REFRESH_MAX_RETRIES",
                0 if first in ("last", "omitted", "repeat") else 3,
            ),
            patch.object(AlexaAPI, "get_notifications", side_effect=fetch) as read,
            patch.object(AlexaAPI, "update_alarm", return_value=True),
            patch.object(AlexaAPI, "disable_alarm", return_value=True) as off,
        ):
            if first in ("conflict", "last", "repeat"):
                schedule(services.hass, login.email, SERIAL, "push")
                await account["notifications_refresh_task"]
                if first in ("last", "repeat"):
                    if worker := account.get("notifications_refresh_task"):
                        await worker
                    assert read.await_count == (4 if first == "repeat" else 3)
                    assert account.get("notifications_refresh_task") is None
                    assert not account["notifications_pending"]
                    return
            elif first in ("older_refresh", "new_occupant"):
                schedule(services.hass, login.email, SERIAL, "push")
                await asyncio.wait_for(started.wait(), timeout=2)
                with pytest.raises(HomeAssistantError, match="changed"):
                    await edit()
            elif newer:
                with pytest.raises(HomeAssistantError, match="changed"):
                    await edit()
            else:
                await edit()
            key = (SERIAL, "idx-1")
            if newer:
                if first == "dismissed":
                    services.hass.bus.async_fire.assert_called_once()
                    assert_dismissal(services, SERIAL, "43")
                    assert (
                        account["notifications"][SERIAL]["Alarm"]["idx-1"]["version"]
                        == "43"
                    )
                if first == "omitted":
                    assert key in account["unverified_alarm_ids"]
                    schedule(services.hass, login.email, SERIAL, "push")
                    await account["notifications_refresh_task"]
                assert key not in account["unverified_alarm_ids"]
                assert await services.disable_alarm(call(alarm_id="idx-1"))
            else:
                off.reset_mock()
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await services.disable_alarm(call(alarm_id="idx-1"))
                off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["skip_next_alarm", "disable_alarm"])
async def test_delete_during_index_command(method):
    async with notification_workers() as (services, login, account, alarm, _):

        async def change(*args):
            assert await services.delete_alarm(call(alarm_id="idx-1"))
            return True

        with (
            patch.object(AlexaAPI, "delete_notification", return_value=True),
            patch.object(AlexaAPI, method, side_effect=change),
            patch.object(
                services, "_publish_alarm_off", wraps=services._publish_alarm_off
            ) as publish,
        ):
            with pytest.raises(HomeAssistantError, match="deleted"):
                await getattr(services, method)(call(alarm_id="idx-1"))
            publish.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["43", 43])
async def test_nonconsecutive_dismissal(version):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        first = {**alarm, "version": "43"}
        newer = {**alarm, "version": "44", "originalTime": "08:30:00.000"}
        services.hass.bus.async_fire.reset_mock()
        with patch.object(AlexaAPI, "get_notifications") as read:
            await refresh_alarm_rows(
                services,
                login,
                account,
                read,
                [first, newer, {**first, "version": version}],
            )
        services.hass.bus.async_fire.assert_called_once()
        assert_dismissal(services, SERIAL, "43")
        assert account["notifications"][SERIAL]["Alarm"]["idx-1"]["version"] == "44"


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
async def test_sparse_cancellation_and_complete_schedule(reverse):
    async with notification_workers() as (services, login, account, alarm, _):
        alarm["version"] = "42"
        changed = {**alarm, "version": "44", "originalTime": "08:30:00.000"}
        sparse = {**changed, "status": "OFF"}
        for field in ("originalTime", "originalDate", "date_time"):
            sparse.pop(field, None)
        rows = [changed, sparse]
        with patch.object(AlexaAPI, "get_notifications") as read:
            await refresh_alarm_rows(
                services, login, account, read, rows[::-1] if reverse else rows
            )
        current = account["notifications"][SERIAL]["Alarm"]["idx-1"]
        assert current["originalTime"] == changed["originalTime"]
        assert current["status"] == "OFF"
