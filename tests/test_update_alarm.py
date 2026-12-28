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
from custom_components.alexa_media.services import (
    ALEXAPY_NOTIFICATION_COOLDOWN,
    UPDATE_ALARM_SCHEMA,
)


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
        ("omit", ["MO", "TU", "WE", "TH", "FR"]),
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
    if days != "omit":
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
@pytest.mark.parametrize("phase", ["read", "cooldown"])
async def test_update_rejects_replaced_login(phase):
    """Reauthentication can replace just the login on the same runtime."""
    alarm = {
        **RECURRING_ALARM,
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001",
        "version": "3613",
    }
    services, login, refresh = services_with_timezone(alarm)
    del services._resolve_device
    account = get_account(services.hass, login.email, login.url)
    account["entities"]["media_player"][SERIAL] = MagicMock(unique_id=SERIAL)
    replacement = MagicMock(email=login.email, url=login.url)
    await services.register()
    handler, schema = next(
        (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
        if args[1] == "update_alarm"
    )
    data = schema(call(alarm_id=alarm["id"], time="08:30:00").data)
    service_call = MagicMock(context=call().context, data=data)

    async def read(session):
        if fetch.await_count == 1 and phase == "cooldown":
            return None
        if session is login and phase == "read":
            account["login_obj"] = replacement
        return [alarm.copy()]

    async def cooldown(_):
        account["login_obj"] = replacement

    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch("custom_components.alexa_media.services.asyncio.sleep", cooldown),
        patch.object(AlexaAPI, "get_notifications", side_effect=read) as fetch,
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as request,
    ):
        registry.return_value.async_get.return_value = MagicMock(
            platform="alexa_media", unique_id=SERIAL
        )
        with pytest.raises(HomeAssistantError, match="changed"):
            await handler(service_call)
        fetch.assert_awaited_once_with(login)
        request.assert_not_awaited()
        refresh.assert_not_called()

        # A deliberate retry resolves the replacement and preserves the radio.
        assert await handler(service_call)
        fetch.assert_awaited_with(replacement)
        request.assert_awaited_once()
        assert request.await_args.args[:3] == ("put", replacement, "/idx-1")
        payload = request.await_args.args[3]
        assert payload["assets"] == [
            {"type": "TONE", "assetId": "MUSIC-" + alarm["musicAlarmId"]}
        ]
        assert payload["trigger"]["recurrence"]["byDay"] == [
            "MO",
            "TU",
            "WE",
            "TH",
            "FR",
        ]
        refresh.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read", "write", "login_check"])
async def test_failed_alarm_request_does_not_reset_new_login(stage):
    """An old session's error must not trigger reauthentication of its replacement."""
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email, login.url)
    replacement = MagicMock(email=login.email, url=login.url)

    async def read(_):
        if stage == "read":
            account["login_obj"] = replacement
            raise AlexapyLoginError
        return [RECURRING_ALARM.copy()]

    async def write(*args):
        if stage == "write":
            account["login_obj"] = replacement
        raise AlexapyLoginError

    async def check():
        if stage == "login_check":
            account["login_obj"] = replacement
        return False

    login.test_loggedin = AsyncMock(side_effect=check)
    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=read),
        patch.object(AlexaAPI, "update_alarm", side_effect=write) as update,
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as report,
        pytest.raises(HomeAssistantError, match="login failed"),
    ):
        await services.update_alarm(edit())
    assert account["login_obj"] is replacement
    assert update.await_count == (0 if stage == "read" else 1)
    report.assert_not_called()
    assert login.test_loggedin.await_count == (1 if stage == "login_check" else 0)
    refresh.assert_not_called()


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
    wait.assert_awaited_once_with(ALEXAPY_NOTIFICATION_COOLDOWN)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,api",
    [
        ("enable_alarm", "enable_alarm"),
        ("disable_alarm", "disable_alarm"),
        ("skip_next_alarm", "skip_next_alarm"),
        ("delete_alarm", "delete_notification"),
    ],
)
@pytest.mark.parametrize("first", ["read", "write", "sibling"])
async def test_alarm_writes_cannot_overlap(operation, api, first):
    """Stop overlapping actions by full ID or by index, including during preflight."""
    alarm = {
        **RECURRING_ALARM,
        "type": "MusicAlarm",
        "musicAlarmId": "station",
        "musicEntity": "Radio Bielefeld",
    }
    services, _, _ = services_with_timezone(alarm)
    await services.register()
    handlers = {
        args[1]: (args[2], kwargs["schema"])
        for args, kwargs in services.hass.services.async_register.call_args_list
    }
    entered, release = asyncio.Event(), asyncio.Event()

    async def invoke(action):
        handler, schema = handlers[action]
        data = (
            call(alarm_id=alarm["id"], time="08:30:00")
            if action == "update_alarm"
            else call(alarm_id="idx-1")
        )
        data.data = schema(data.data)
        return await handler(data)

    async def pause(result):
        entered.set()
        await release.wait()
        return result

    async def read(_):
        return await pause([alarm]) if first == "read" else [alarm]

    async def write(*args):
        return await pause(True) if first == "write" else True

    async def sibling(*args):
        return await pause(True) if first == "sibling" else True

    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=read) as lookup,
        patch.object(AlexaAPI, "update_alarm", side_effect=write) as change,
        patch.object(AlexaAPI, api, side_effect=sibling) as other,
    ):
        before, after = (
            (operation, "update_alarm")
            if first == "sibling"
            else ("update_alarm", operation)
        )
        task = asyncio.create_task(invoke(before))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            with pytest.raises(HomeAssistantError, match="in progress"):
                await invoke(after)
            if first == "sibling":
                assert lookup.await_count == (1 if operation == "enable_alarm" else 0)
                change.assert_not_awaited()
            else:
                other.assert_not_awaited()
        finally:
            release.set()
            await task
        assert await invoke(after)
        change.assert_awaited_once()
        other.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule",
    [{"interval": 2, "byWeekDays": ["MO"]}, {"endDate": "2027-01-01"}, {"count": 4}],
)
async def test_unsupported_repeat_constraints(rule):
    alarm = {**RECURRING_ALARM, "rRuleData": rule}
    services, _, _ = services_with_timezone(alarm)
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(AlexaAPI, "update_alarm") as update,
        pytest.raises(ServiceValidationError, match="recurrence"),
    ):
        await services.update_alarm(edit())
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interval, freq", [(1, "WEEKLY"), (None, "WEEKLY"), (1, None), (None, None)]
)
async def test_custom_weekdays_survive_time_only_edit(interval, freq):
    alarm = {
        **RECURRING_ALARM,
        "recurringPattern": "XXXX-WXX-1",
        "rRuleData": {"byWeekDays": ["MO", "WE"], "interval": interval, "freq": freq},
    }
    services, login, _ = services_with_timezone(alarm)
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(AlexaAPI, "update_alarm", return_value=True) as update,
    ):
        await services.update_alarm(edit())
    update.assert_awaited_once_with(
        login,
        "idx-1",
        "2026-10-21T08:30:00",
        {"freq": "WEEKLY", "byDay": ["MO", "WE"], "interval": 1},
        alarm["sound"]["id"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("logged_in", [True, False])
async def test_update_login_error_skips_refresh(logged_in):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    login.test_loggedin = AsyncMock(return_value=logged_in)
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[RECURRING_ALARM]),
        patch.object(AlexaAPI, "update_alarm", side_effect=AlexapyLoginError) as write,
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(HomeAssistantError, match="login failed"),
    ):
        await services.update_alarm(edit())
    write.assert_awaited_once()
    login.test_loggedin.assert_awaited_once()
    assert relogin.called is not logged_in
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "zone", [None, "", "Unknown/Zone", 42, ["UTC"], "../UTC", "/UTC"]
)
async def test_invalid_echo_timezone_refuses_edit(zone):
    alarm = {**RECURRING_ALARM, "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    get_account(services.hass, login.email)["devices"]["media_player"][SERIAL][
        "timeZoneId"
    ] = zone
    with (
        patch.object(AlexaAPI, "get_notifications") as read,
        patch.object(AlexaAPI, "_alarm_request") as write,
        pytest.raises(ServiceValidationError, match="timezone"),
    ):
        await services.update_alarm(edit())
    read.assert_not_awaited()
    write.assert_not_awaited()
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create_alarm", "enable_alarm"])
@pytest.mark.parametrize("zone", ["Unknown/Zone", 42, ["UTC"], "../UTC", "/UTC"])
async def test_invalid_timezone_refuses_scheduling(operation, zone):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    get_account(services.hass, login.email)["devices"]["media_player"][SERIAL][
        "timeZoneId"
    ] = zone
    data = call(time=datetime.time(8, 30), days=["weekdays"], alarm_id="idx-1")
    with (
        patch.object(AlexaAPI, "_alarm_request") as write,
        pytest.raises(ServiceValidationError, match="timezone"),
    ):
        await getattr(services, operation)(data)
    write.assert_not_awaited()
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create_alarm", "update_alarm"])
@pytest.mark.parametrize(
    "asset", ["tone-new", "MUSIC-00000000-0000-4000-8000-000000000001"]
)
async def test_explicit_alarm_asset(operation, asset):
    alarm = {**RECURRING_ALARM, "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    login.url = "amazon.com"
    account = get_account(services.hass, login.email)
    account["login_obj"] = login
    account["notifications"][SERIAL]["Alarm"]["music"] = {
        **alarm,
        "id": "music",
        "notificationIndex": "music",
        "type": "MusicAlarm",
        "musicEntity": "Radio Bielefeld",
        "musicAlarmId": "00000000-0000-4000-8000-000000000001",
    }
    data = (
        edit(sound_id=asset)
        if operation == "update_alarm"
        else call(time=datetime.time(8, 30), days=[], sound_id=asset)
    )
    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(
            AlexaAPI,
            "get_notification_sounds",
            return_value=[{"id": "tone-new", "displayName": "New tone"}],
        ),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as request,
    ):
        assert await getattr(services, operation)(data)
    assert request.await_args.args[3]["assets"] == [{"type": "TONE", "assetId": asset}]
    refresh.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "catalog, error, message",
    [
        ([], HomeAssistantError, "Could not read the sound catalog"),
        (None, HomeAssistantError, "Could not read the sound catalog"),
        ([{"id": "other"}], ServiceValidationError, "Unknown alarm sound"),
    ],
)
async def test_unknown_asset_refuses_write(catalog, error, message):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    with (
        patch.object(AlexaAPI, "get_notification_sounds", return_value=catalog),
        patch.object(AlexaAPI, "_alarm_request") as write,
        pytest.raises(error, match=message),
    ):
        await services.update_alarm(edit(sound_id="unknown"))
    write.assert_not_awaited()
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create_alarm", "update_alarm"])
@pytest.mark.parametrize(
    "failure",
    [AlexapyLoginError, AlexapyConnectionError, TimeoutError, asyncio.CancelledError],
)
async def test_catalog_failure_does_not_write(operation, failure):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    login.test_loggedin = AsyncMock(return_value=False)
    get_account(services.hass, login.email)["login_obj"] = login
    data = (
        edit(sound_id="tone-new")
        if operation == "update_alarm"
        else call(time=datetime.time(8, 30), days=[], sound_id="tone-new")
    )

    async def read(*args):
        if failure is TimeoutError:
            async with asyncio.timeout(0.01):
                await asyncio.Event().wait()
        raise failure

    with (
        patch.object(AlexaAPI, "get_notification_sounds", side_effect=read),
        patch.object(AlexaAPI, "_alarm_request") as write,
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(
            asyncio.CancelledError
            if failure is asyncio.CancelledError
            else HomeAssistantError
        ),
    ):
        await getattr(services, operation)(data)
    write.assert_not_awaited()
    refresh.assert_not_called()
    assert relogin.called is (failure is AlexapyLoginError)


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [["today"], []])
async def test_catalog_delay_recalculates_schedule(days):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    get_account(services.hass, login.email)["login_obj"] = login
    initial = NOW.replace(tzinfo=datetime.UTC, hour=8, minute=29, second=59)
    later = initial + datetime.timedelta(seconds=2)

    async def read(*args):
        now.return_value = later
        return [{"id": "tone-new"}]

    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now", return_value=initial
        ) as now,
        patch.object(AlexaAPI, "get_notification_sounds", side_effect=read),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
    ):
        data = call(time=datetime.time(8, 30), days=days, sound_id="tone-new")
        if days:
            with pytest.raises(ServiceValidationError, match="already passed"):
                await services.create_alarm(data)
            write.assert_not_awaited()
        else:
            assert await services.create_alarm(data)
            assert (
                write.await_args.args[3]["trigger"]["scheduledTime"]
                == "2026-10-21T08:30:00"
            )


@pytest.mark.asyncio
async def test_enable_after_sound_edit_does_not_replay_stale_asset():
    alarm = {**RECURRING_ALARM, "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)
    account["login_obj"] = login
    remote = {**alarm, "sound": {"id": "tone-new"}, "version": "3615"}
    with (
        patch.object(
            AlexaAPI, "get_notification_sounds", return_value=[{"id": "tone-new"}]
        ),
        patch.object(
            AlexaAPI, "get_notifications", side_effect=[[alarm], [remote], [remote]]
        ),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
    ):
        assert await services.update_alarm(edit(sound_id="tone-new"))
        with pytest.raises(HomeAssistantError, match="changed|refresh"):
            await services.enable_alarm(call(alarm_id="idx-1"))
        write.assert_awaited_once()
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = remote
        assert await services.enable_alarm(call(alarm_id="idx-1"))
        assert write.await_args.args[3]["assets"] == [
            {"type": "TONE", "assetId": "tone-new"}
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_enable_waits_for_disable_refresh(lost):
    alarm = {**RECURRING_ALARM, "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)
    remote = {**alarm, "status": "OFF", "version": "3614"}

    async def publish():
        await asyncio.sleep(0)
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = remote
        account["notifications_pending"].clear()

    def schedule(*args, **kwargs):
        index = kwargs.get("notification_index")
        account["notifications_pending"].add((SERIAL, index) if index else SERIAL)
        account["notifications_refresh_task"] = asyncio.create_task(publish())

    refresh.side_effect = schedule

    async def send(*args):
        if args[2].endswith("/cancel") and lost:
            async with asyncio.timeout(0.01):
                await asyncio.Event().wait()
        return MagicMock(status=204)

    with (
        patch.object(AlexaAPI, "get_notifications", return_value=[remote]),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(side_effect=send),
        ) as request,
    ):
        if lost:
            with pytest.raises(HomeAssistantError):
                await services.disable_alarm(call(alarm_id="idx-1"))
        else:
            await services.disable_alarm(call(alarm_id="idx-1"))
        await services.enable_alarm(call(alarm_id="idx-1"))
        assert request.await_args.args[2] == "/idx-1/activate"
        assert request.await_args.args[3]["assets"] == [
            {"type": "TONE", "assetId": alarm["sound"]["id"]}
        ]
        await account["notifications_refresh_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [True, False])
async def test_enable_guard_during_refresh(timeout):
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    account = get_account(services.hass, login.email)
    account["notifications_pending"].add(SERIAL)
    started = asyncio.Event()
    release = asyncio.Event()

    async def publish():
        started.set()
        await release.wait()
        account["notifications_pending"].clear()

    task = asyncio.create_task(publish())
    account["notifications_refresh_task"] = task
    limit = asyncio.timeout
    with (
        patch(
            "custom_components.alexa_media.services.asyncio.timeout",
            side_effect=lambda n: limit(0.01 if timeout and n == 30 else n),
        ),
        patch.object(AlexaAPI, "get_notifications", return_value=[RECURRING_ALARM]),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
    ):
        pending = asyncio.create_task(services.enable_alarm(call(alarm_id="idx-1")))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0)
            if timeout:
                with pytest.raises(HomeAssistantError, match="refresh"):
                    await asyncio.wait_for(pending, 1)
                assert not task.done()
                write.assert_not_awaited()
            else:
                with pytest.raises(HomeAssistantError, match="progress"):
                    await services.disable_alarm(call(alarm_id="idx-1"))
                write.assert_not_awaited()
        finally:
            release.set()
            await task
            await asyncio.gather(pending, return_exceptions=True)
        if not timeout:
            assert pending.result()
            write.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["gap", "midnight", "orphan", "error", "relogin", "zone"]
)
async def test_enable_refresh_boundaries(case):
    alarm = {**RECURRING_ALARM, "status": "OFF", "version": "3614"}
    initial = NOW.replace(tzinfo=datetime.UTC)
    if case == "gap":
        initial = datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.UTC)
        alarm.update(
            originalDate="2026-03-29",
            originalTime="01:30:00.000",
            rRuleData={"byWeekDays": ["SU"]},
        )
    if case == "midnight":
        initial = datetime.datetime(2026, 10, 20, 23, 59, 55, tzinfo=datetime.UTC)
        alarm.update(
            originalDate="2026-10-21",
            originalTime="00:00:05.000",
            recurringPattern=None,
        )
    services, login, refresh = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)
    if case == "gap":
        account["devices"]["media_player"][SERIAL]["timeZoneId"] = "Europe/London"

    async def publish():
        await asyncio.sleep(0)
        if case == "error":
            raise ValueError("invalid notification")
        if case == "midnight":
            clock.return_value = initial + datetime.timedelta(seconds=15)
        if case == "zone":
            account["devices"]["media_player"][SERIAL]["timeZoneId"] = "Europe/Berlin"
        account["notifications_pending"].clear()

    def schedule(*args, **kwargs):
        account["notifications_refresh_task"] = asyncio.create_task(publish())

    async def read(_):
        if case == "relogin":
            account["login_obj"] = MagicMock(email=login.email, url=login.url)
            raise AlexapyLoginError
        return [alarm.copy()]

    refresh.side_effect = schedule
    login.test_loggedin = AsyncMock(return_value=False)
    if case in ("orphan", "error", "midnight", "zone"):
        account["notifications_pending"].add(SERIAL)
        if case != "orphan":
            schedule()
    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now", return_value=initial
        ) as clock,
        patch.object(AlexaAPI, "get_notifications", side_effect=read),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as report,
    ):
        if case in ("gap", "orphan"):
            assert await services.enable_alarm(call(alarm_id="idx-1"))
            write.assert_awaited_once()
            if case == "gap":
                assert (
                    write.await_args.args[3]["trigger"]["scheduledTime"]
                    == "2026-04-05T01:30:00"
                )
            await account["notifications_refresh_task"]
        else:
            with pytest.raises(HomeAssistantError):
                await services.enable_alarm(call(alarm_id="idx-1"))
            write.assert_not_awaited()
            report.assert_not_called()
            login.test_loggedin.assert_not_awaited()


@pytest.mark.asyncio
async def test_tomorrow_stays_relative_to_request_across_midnight():
    services, login, refresh = services_with_timezone(RECURRING_ALARM)
    initial = datetime.datetime(2026, 10, 20, 23, 59, 55, tzinfo=datetime.UTC)

    async def read(*args):
        clock.return_value = initial + datetime.timedelta(seconds=10)
        return [{"id": "tone-new"}]

    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now", return_value=initial
        ) as clock,
        patch.object(AlexaAPI, "get_notification_sounds", side_effect=read),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
    ):
        await services.create_alarm(
            call(time=datetime.time(8, 30), days=["tomorrow"], sound_id="tone-new")
        )
    assert write.await_args.args[3]["trigger"]["scheduledTime"] == "2026-10-21T08:30:00"


@pytest.mark.asyncio
async def test_edit_tomorrow_across_midnight():
    alarm = {**RECURRING_ALARM, "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    initial = datetime.datetime(2026, 10, 20, 23, 59, 55, tzinfo=datetime.UTC)

    async def read(*args):
        clock.return_value = initial + datetime.timedelta(seconds=10)
        return [{"id": "tone-new"}]

    with (
        patch(
            "custom_components.alexa_media.services.dt_util.now", return_value=initial
        ) as clock,
        patch.object(AlexaAPI, "get_notification_sounds", side_effect=read),
        patch.object(AlexaAPI, "get_notifications", return_value=[alarm]),
        patch.object(
            AlexaAPI,
            "_alarm_request",
            new=AsyncMock(return_value=MagicMock(status=204)),
        ) as write,
    ):
        await services.update_alarm(edit(days=["tomorrow"], sound_id="tone-new"))
    assert write.await_args.args[3]["trigger"]["scheduledTime"] == "2026-10-21T08:30:00"


@pytest.mark.asyncio
async def test_enable_recovers_after_lost_enable_response():
    alarm = {**RECURRING_ALARM, "status": "OFF", "version": "3613"}
    services, login, refresh = services_with_timezone(alarm)
    account = get_account(services.hass, login.email)
    remote = {**alarm, "status": "ON", "version": "3614"}

    async def publish():
        await asyncio.sleep(0)
        account["notifications"][SERIAL]["Alarm"]["idx-1"] = remote
        account["notifications_pending"].clear()

    def schedule(*args, **kwargs):
        account["notifications_pending"].add(SERIAL)
        account["notifications_refresh_task"] = asyncio.create_task(publish())

    refresh.side_effect = schedule

    async def send(*args):
        if request.await_count == 1:
            async with asyncio.timeout(0.01):
                await asyncio.Event().wait()
        return MagicMock(status=204)

    with (
        patch.object(AlexaAPI, "get_notifications", side_effect=[[alarm], [remote]]),
        patch.object(
            AlexaAPI, "_alarm_request", new=AsyncMock(side_effect=send)
        ) as request,
    ):
        with pytest.raises(HomeAssistantError):
            await services.enable_alarm(call(alarm_id="idx-1"))
        await services.enable_alarm(call(alarm_id="idx-1"))
        assert request.await_count == 2
        assert request.await_args.args[3]["assets"] == [
            {"type": "TONE", "assetId": alarm["sound"]["id"]}
        ]
        await account["notifications_refresh_task"]
