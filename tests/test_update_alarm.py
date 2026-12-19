"""Test editing active alarms through Alexa Media Player and AlexaPy."""

import asyncio
import copy
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, AlexapyLoginError
from alexapy.errors import AlexapyConnectionError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from test_alarm_services import (
    DEVICE_TYPE,
    NOW,
    RECURRING_ALARM,
    SERIAL,
    call,
    make_services,
)
import voluptuous as vol

from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.services import UPDATE_ALARM_SCHEMA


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
    return services, login, refresh


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["id", "notificationIndex"])
@pytest.mark.parametrize("music", [False, True])
@pytest.mark.parametrize(
    "days,expected",
    [
        (None, ["MO", "TU", "WE", "TH", "FR"]),
        ([], None),
        (["tue", "sat"], ["TU", "SA"]),
    ],
)
async def test_registered_update_preserves_alarm(selector, music, days, expected):
    """Edit through the registered handler and real AlexaPy payload builder."""
    alarm = {
        **RECURRING_ALARM,
        "status": "ON",
        "type": "MusicAlarm" if music else "Alarm",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001" if music else None,
        "musicEntity": "Radio Bielefeld" if music else None,
        "provider": None,
        "version": "3613",
        "rRuleData": None,
    }
    original = copy.deepcopy(alarm)
    services, login, refresh = services_with_timezone(alarm)
    await services.register()
    registered = {
        args[1]: (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
    }
    handler, schema = registered["update_alarm"]
    data = {"alarm_id": alarm[selector], "time": "08:30:00"}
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
    request.assert_awaited_once()
    refresh.assert_called_once_with(
        services.hass,
        login.email,
        device_serial=SERIAL,
        reason="update_alarm",
        url=login.url,
    )
    assert alarm == original


@pytest.mark.asyncio
async def test_registered_update_refuses_disabled_alarm():
    """The schedule endpoint would turn a disabled alarm on."""
    alarm = {**RECURRING_ALARM, "status": "OFF", "version": "3613"}
    services, _, refresh = services_with_timezone(alarm)

    await services.register()
    handler, schema = next(
        (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
        if args[1] == "update_alarm"
    )
    data = schema(call(alarm_id=alarm["id"], time="08:30:00").data)
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as request,
        pytest.raises(ServiceValidationError, match="active"),
    ):
        await handler(MagicMock(context=call().context, data=data))
    request.assert_not_awaited()
    refresh.assert_not_called()


def edit(**data):
    return call(alarm_id="idx-1", time=datetime.time(8, 30), **data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "SNOOZED"},
        {"notificationIndex": None},
        {"id": ""},
        {"sound": {}},
        {"recurringPattern": "UNKNOWN"},
        {"recurringPattern": "P1M"},
        {"type": "MusicAlarm", "musicEntity": "Radio Bielefeld"},
        {"rRuleData": {"byWeekDays": ["MO", "XX"]}},
        {"recurringPattern": None, "originalDate": None},
    ],
)
async def test_invalid_alarm_never_writes(changes):
    alarm = {**RECURRING_ALARM, **changes}
    services, _, _ = services_with_timezone(alarm)
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(AlexaAPI, "update_alarm") as update,
        pytest.raises(ServiceValidationError),
    ):
        await services.update_alarm(edit())
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "disabled",
        "replaced",
        "missing",
        "ambiguous",
        "zone",
        "push",
        "timeout",
        "login",
        "unavailable",
        "pending",
        "sound",
    ],
)
async def test_verify_before_edit(change):
    alarm = copy.deepcopy(RECURRING_ALARM)
    services, login, _ = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)

    async def read(_):
        if change == "zone":
            account["devices"]["media_player"][SERIAL]["timeZoneId"] = "Europe/Berlin"
        if change == "push":
            account["notifications"][SERIAL]["Alarm"]["idx-1"] = {
                **alarm,
                "status": "OFF",
            }
        if change == "pending":
            account["notifications_pending"].add(SERIAL)
        if change == "sound":
            alarm["sound"]["id"] = "another"
        if change == "timeout":
            async with asyncio.timeout(0.01):
                await asyncio.Event().wait()
        if change == "login":
            raise AlexapyLoginError
        return {
            "disabled": [{**alarm, "status": "OFF"}],
            "missing": [],
            "ambiguous": [alarm, alarm],
            "replaced": [{**alarm, "id": "another"}],
            "unavailable": None,
        }.get(change, [alarm])

    login.test_loggedin = AsyncMock(return_value=True)
    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=read),
        patch("custom_components.alexa_media.services.asyncio.sleep", new=AsyncMock()),
        patch.object(AlexaAPI, "update_alarm") as update,
        pytest.raises(HomeAssistantError),
    ):
        await services.update_alarm(edit())
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_off_after_cooldown():
    alarm = {**RECURRING_ALARM, "recurringPattern": None}
    services, login, _ = services_with_timezone(alarm)
    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=[None, [alarm]]),
        patch(
            "custom_components.alexa_media.services.asyncio.sleep", new=AsyncMock()
        ) as wait,
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
    ):
        await services.update_alarm(edit())
    wait.assert_awaited_once_with(10)
    update.assert_awaited_once_with(
        login, "idx-1", "2026-10-21T08:30:00", None, alarm["sound"]["id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [False, TimeoutError, AlexapyConnectionError, asyncio.CancelledError]
)
async def test_refresh_after_uncertain_write(failure):
    """An applied change with a lost response must not be overwritten on retry."""
    alarm = {
        **RECURRING_ALARM,
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "station",
    }
    services, login, refresh = services_with_timezone(alarm)
    alarms = get_account(services.hass, login.email)["notifications"][SERIAL]["Alarm"]
    remote = {**alarm, "recurringPattern": "XXXX-WE"}
    error = (
        asyncio.CancelledError
        if failure is asyncio.CancelledError
        else HomeAssistantError
    )

    async def send(*args):
        if request.await_count == 1:
            if failure is TimeoutError:
                async with asyncio.timeout(0.01):
                    await asyncio.Event().wait()
            if failure:
                raise failure
            return None
        return MagicMock(status=204)

    with (
        patch.object(
            AlexaAPI, "get_notifications", side_effect=[[alarm], [remote], [remote]]
        ),
        patch.object(
            AlexaAPI, "_alarm_request", new=AsyncMock(side_effect=send)
        ) as request,
    ):
        with pytest.raises(error):
            await services.update_alarm(edit(days=["weekends"]))
        refresh.assert_called_once()
        with pytest.raises(HomeAssistantError):
            await services.update_alarm(edit())
        request.assert_awaited_once()
        alarms["idx-1"] = remote
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(9)))
        payload = request.await_args.args[3]
        assert payload["trigger"]["scheduledTime"] == "2026-10-24T09:00:00"
        assert payload["trigger"]["recurrence"]["byDay"] == ["SA", "SU"]
        assert payload["assets"] == [{"type": "TONE", "assetId": "MUSIC-station"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False])
async def test_concurrent_edit(changed):
    services, login, _ = services_with_timezone(RECURRING_ALARM)
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(_):
        entered.set()
        await release.wait()
        return [RECURRING_ALARM]

    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=read),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
    ):
        task = asyncio.create_task(services.update_alarm(edit()))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            with pytest.raises(HomeAssistantError, match="progress"):
                await services.update_alarm(edit())
            if changed:
                get_account(services.hass, login.email)["notifications"][SERIAL][
                    "Alarm"
                ]["idx-1"] = {**RECURRING_ALARM, "status": "OFF"}
        finally:
            release.set()
        if changed:
            with pytest.raises(HomeAssistantError, match="changed"):
                await task
            update.assert_not_awaited()
        else:
            await task
            update.assert_awaited_once()


def test_local_time_required():
    with pytest.raises(vol.Invalid):
        UPDATE_ALARM_SCHEMA(
            call(alarm_id="idx-1", time=datetime.time(7, tzinfo=datetime.UTC)).data
        )
