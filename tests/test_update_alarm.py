"""Regression tests for editing existing tone and music alarms."""

import asyncio
import copy
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, AlexapyLoginError
from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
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

from custom_components.alexa_media.services import UPDATE_ALARM_SCHEMA


@pytest.fixture(autouse=True)
def frozen_update_time():
    """Keep schedule calculations deterministic."""
    with patch("custom_components.alexa_media.services.dt_util.now", return_value=NOW):
        yield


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
    services, login, refresh = make_services(alarm)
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
    with patch.object(
        AlexaAPI, "_alarm_request", new=AsyncMock(return_value=response)
    ) as request:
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
    services, _, refresh = make_services({**RECURRING_ALARM, **changes})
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
    services, _, _ = make_services({**RECURRING_ALARM, "status": status})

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
    assert disable.await_count == (1 if status == "OFF" else 0)


@pytest.mark.asyncio
async def test_restore_failure_is_explicit():
    """Warn that a disabled alarm may now be active if the second write fails."""
    services, _, _ = make_services({**RECURRING_ALARM, "status": "OFF"})
    with (
        patch.object(AlexaAPI, "update_alarm", new=AsyncMock(return_value=True)),
        patch.object(AlexaAPI, "disable_alarm", new=AsyncMock(return_value=False)),
        pytest.raises(HomeAssistantError, match="may be enabled"),
    ):
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))


@pytest.mark.asyncio
async def test_permission_denial_and_missing_alarm():
    """Reject unauthorized requests and cross-device IDs before API invocation."""
    services, _, _ = make_services(RECURRING_ALARM)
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
    services, _, _ = make_services(
        {**ALARM, "status": "ON", "originalDate": "2026-10-25"}
    )
    with patch.object(
        AlexaAPI, "update_alarm", new=AsyncMock(return_value=True)
    ) as update:
        await services.update_alarm(call(alarm_id="idx-1", time=datetime.time(8, 30)))
    assert update.await_args.args[2:4] == ("2026-10-25T08:30:00", None)


@pytest.mark.asyncio
async def test_disabled_alarm_too_close_is_rejected():
    """Avoid briefly enabling an alarm whose ring is imminent."""
    services, _, _ = make_services({**RECURRING_ALARM, "status": "OFF"})
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        with pytest.raises(ServiceValidationError, match="five minutes"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(7, 3))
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
    services, _, _ = make_services({**ALARM, "originalDate": date})
    with patch.object(AlexaAPI, "update_alarm", new=AsyncMock()) as update:
        with pytest.raises(ServiceValidationError, match="original date"):
            await services.update_alarm(
                call(alarm_id="idx-1", time=datetime.time(8, 30))
            )
    update.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_restoration_recovers_from_login_failure():
    """Recover the intermittent 401 observed while cancelling a live test alarm."""
    services, login, refresh = make_services({**RECURRING_ALARM, "status": "OFF"})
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
