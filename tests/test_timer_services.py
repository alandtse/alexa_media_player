"""Tests for the dedicated Echo timer cancellation service."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from alexapy import AlexaAPI
from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
import pytest
from runtime_test_helpers import install_account
from test_alarm_services import (
    ALARM,
    DEVICE_TYPE,
    EMAIL,
    ENTITY_ID,
    SERIAL,
    call,
    make_services,
)
import voluptuous as vol

from custom_components.alexa_media.const import DATA_ALEXAMEDIA, DOMAIN
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.sensor import TimerSensor
from custom_components.alexa_media.services import DELETE_TIMER_SCHEMA

TIMER = {
    "id": "timer-1",
    "notificationIndex": "timer-idx",
    "deviceSerialNumber": SERIAL,
    "deviceType": DEVICE_TYPE,
    "type": "Timer",
    "version": "1",
    "status": "ON",
    "remainingTime": 60000,
}


def add_timer(services):
    get_account(services.hass, EMAIL)["notifications"][SERIAL]["Timer"] = {
        "timer-idx": TIMER
    }


def test_delete_timer_schema_requires_timer_id():
    """Timer deletion has its own public identifier field."""
    data = {"entity_id": ENTITY_ID, "timer_id": "timer-1"}
    assert DELETE_TIMER_SCHEMA(data) == data
    with pytest.raises(vol.Invalid):
        DELETE_TIMER_SCHEMA({"entity_id": ENTITY_ID, "alarm_id": "timer-1"})


@pytest.mark.asyncio
@pytest.mark.parametrize("timer_id", ["timer-1", "timer-idx"])
async def test_delete_timer_deletes_a_timer(timer_id):
    """Delete the requested timer and gate its event before awaiting Amazon."""
    services, login, schedule = make_services()
    add_timer(services)
    sensor = MagicMock()
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }

    async def accept_delete(_login, _notification):
        sensor.begin_timer_cancellation.assert_called_once_with(TIMER)
        sensor.finish_timer_cancellation.assert_not_called()
        return True

    with patch.object(
        AlexaAPI, "delete_notification", autospec=True, side_effect=accept_delete
    ) as delete:
        assert await services.delete_timer(call(timer_id=timer_id))

    assert delete.call_args.args[0] is login
    assert delete.call_args.args[1] == TIMER
    sensor.begin_timer_cancellation.assert_called_once_with(TIMER)
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=True
    )
    schedule.assert_called_once_with(
        services.hass, EMAIL, device_serial=SERIAL, reason="delete_timer", url=login.url
    )


@pytest.mark.asyncio
async def test_refused_timer_delete_does_not_suppress_event():
    """A timer that Amazon refuses to cancel must still be allowed to expire."""
    services, login, schedule = make_services()
    add_timer(services)
    sensor = MagicMock()
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }
    with (
        patch.object(
            AlexaAPI, "delete_notification", autospec=True, return_value=False
        ) as delete,
        pytest.raises(HomeAssistantError, match="Amazon refused delete_timer"),
    ):
        await services.delete_timer(call(timer_id="timer-1"))

    delete.assert_awaited_once()
    sensor.begin_timer_cancellation.assert_called_once_with(TIMER)
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=False
    )
    schedule.assert_called_once_with(
        services.hass, EMAIL, device_serial=SERIAL, reason="delete_timer", url=login.url
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError, AlexapyConnectionError])
async def test_ambiguous_timer_delete_requests_refresh(error):
    """A lost response requires reconciliation, not a confirmed cancellation."""
    services, login, schedule = make_services()
    add_timer(services)
    sensor = MagicMock()
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }

    async def lose_response(_login, _notification):
        if error is TimeoutError:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        raise error

    with (
        patch.object(
            AlexaAPI, "delete_notification", autospec=True, side_effect=lose_response
        ),
        pytest.raises(HomeAssistantError, match="Couldn't reach Amazon"),
    ):
        await services.delete_timer(call(timer_id="timer-1"))

    sensor.begin_timer_cancellation.assert_called_once_with(TIMER)
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=None
    )
    schedule.assert_called_once_with(
        services.hass, EMAIL, device_serial=SERIAL, reason="delete_timer", url=login.url
    )


@pytest.mark.asyncio
async def test_cancelled_timer_delete_requests_refresh():
    """Reconcile an interrupted DELETE without swallowing task cancellation."""
    services, login, schedule = make_services()
    add_timer(services)
    sensor = MagicMock()
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }
    request_sent = asyncio.Event()

    async def interrupted_delete(_login, _notification):
        request_sent.set()
        await asyncio.Event().wait()

    with patch.object(
        AlexaAPI, "delete_notification", autospec=True, side_effect=interrupted_delete
    ) as delete:
        task = asyncio.create_task(services.delete_timer(call(timer_id="timer-1")))
        await asyncio.wait_for(request_sent.wait(), timeout=1)
        task.cancel("timer request cancelled")
        with pytest.raises(asyncio.CancelledError, match="timer request cancelled"):
            await task

    assert task.cancelled()
    delete.assert_awaited_once_with(login, TIMER)
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=None
    )
    schedule.assert_called_once_with(
        services.hass, EMAIL, device_serial=SERIAL, reason="delete_timer", url=login.url
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [TimeoutError, asyncio.CancelledError])
async def test_unregistered_timer_sensor_preserves_delete_error(error_type):
    """A disabled sensor must not mask the deletion error or retain a gate."""
    services, login, schedule = make_services()
    add_timer(services)
    client = SimpleNamespace(unique_id=SERIAL, assumed_state=False)
    sensor = TimerSensor(client, {}, EMAIL)
    assert sensor.hass is None
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }
    error = error_type("delete response lost")
    expected = (
        asyncio.CancelledError
        if isinstance(error, asyncio.CancelledError)
        else HomeAssistantError
    )
    with (
        patch.object(
            AlexaAPI, "delete_notification", autospec=True, side_effect=error
        ) as delete,
        patch("custom_components.alexa_media.sensor.async_call_later") as later,
        pytest.raises(expected) as caught,
    ):
        await services.delete_timer(call(timer_id="timer-1"))

    if isinstance(error, asyncio.CancelledError):
        assert caught.value is error
    else:
        assert caught.value.__cause__ is error
    assert not sensor._pending_timer_cancellations
    later.assert_not_called()
    delete.assert_awaited_once_with(login, TIMER)
    schedule.assert_called_once_with(
        services.hass, EMAIL, device_serial=SERIAL, reason="delete_timer", url=login.url
    )


@pytest.mark.asyncio
async def test_throttled_timer_delete_releases_gate():
    """A definitive rate-limit response does not leave the event gated."""
    services, _, schedule = make_services()
    add_timer(services)
    sensor = MagicMock()
    get_account(services.hass, EMAIL)["entities"]["sensor"] = {
        SERIAL: {"Timer": sensor}
    }
    with (
        patch.object(
            AlexaAPI,
            "delete_notification",
            autospec=True,
            side_effect=AlexapyTooManyRequestsError("throttled"),
        ),
        pytest.raises(HomeAssistantError, match="Couldn't reach Amazon"),
    ):
        await services.delete_timer(call(timer_id="timer-1"))
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=False
    )
    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_delete_timer_refreshes_only_selected_marketplace(
    hass, enable_custom_integrations
):
    """Route a timer deletion to the selected site, even with a shared email."""
    assert await async_setup_component(hass, DOMAIN, {})
    services = hass.data[DATA_ALEXAMEDIA]["services"]
    accounts = {}
    for url in ("amazon.com", "amazon.ca"):
        login = MagicMock(email=EMAIL, url=url)
        schedule = MagicMock()
        sensor = MagicMock()
        install_account(
            hass,
            EMAIL,
            {
                "login_obj": login,
                "notifications": {SERIAL: {"Timer": {"timer-idx": TIMER.copy()}}},
                "schedule_notifications_refresh": schedule,
                "entities": {"sensor": {SERIAL: {"Timer": sensor}}},
            },
            url=url,
        )
        accounts[url] = (login, schedule, sensor)

    login, schedule, sensor = accounts["amazon.ca"]
    with (
        patch.object(
            services, "_resolve_device", return_value=(login, SERIAL, DEVICE_TYPE)
        ),
        patch.object(
            AlexaAPI, "delete_notification", autospec=True, return_value=True
        ) as delete,
    ):
        await hass.services.async_call(
            DOMAIN,
            "delete_timer",
            {"entity_id": ENTITY_ID, "timer_id": "timer-1"},
            blocking=True,
        )

    delete.assert_awaited_once_with(login, TIMER)
    schedule.assert_called_once_with(
        hass, EMAIL, device_serial=SERIAL, reason="delete_timer"
    )
    sensor.begin_timer_cancellation.assert_called_once_with(TIMER)
    sensor.finish_timer_cancellation.assert_called_once_with(
        sensor.begin_timer_cancellation.return_value, success=True
    )
    accounts["amazon.com"][1].assert_not_called()
    accounts["amazon.com"][2].begin_timer_cancellation.assert_not_called()
    accounts["amazon.com"][2].finish_timer_cancellation.assert_not_called()


@pytest.mark.asyncio
async def test_other_alarm_services_never_find_a_timer():
    """Alarm services must not resolve a timer ID."""
    services, _, schedule = make_services()
    add_timer(services)
    with (
        patch.object(AlexaAPI, "disable_alarm", autospec=True) as disable,
        pytest.raises(ServiceValidationError),
    ):
        await services.disable_alarm(call(alarm_id="timer-1"))
    disable.assert_not_awaited()
    schedule.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service", "field"), [("delete_alarm", "alarm_id"), ("delete_timer", "timer_id")]
)
@pytest.mark.parametrize("notification_id", ["timer-1", "timer-idx"])
async def test_delete_actions_resolve_only_their_notification_kind(
    service, field, notification_id
):
    """A colliding ID or index cannot redirect deletion to another kind."""
    alarm = {**ALARM, "id": TIMER["id"], "notificationIndex": "timer-idx"}
    services, login, _ = make_services(alarm)
    account = get_account(services.hass, EMAIL)
    account["notifications"][SERIAL]["Alarm"] = {"timer-idx": alarm}
    add_timer(services)
    with patch.object(
        AlexaAPI, "delete_notification", autospec=True, return_value=True
    ) as delete:
        assert await getattr(services, service)(call(**{field: notification_id}))

    sent = (
        TIMER
        if service == "delete_timer"
        else {key: value for key, value in alarm.items() if key != "date_time"}
    )
    delete.assert_awaited_once_with(login, sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service", "field", "notification_id"),
    [
        ("delete_alarm", "alarm_id", "timer-1"),
        ("delete_timer", "timer_id", "idx-1"),
    ],
)
async def test_delete_actions_do_not_fall_through(service, field, notification_id):
    """A stale ID cannot fall through to a matching notification of another kind."""
    services, _, schedule = make_services()
    add_timer(services)
    with (
        patch.object(AlexaAPI, "delete_notification", autospec=True) as delete,
        pytest.raises(ServiceValidationError),
    ):
        await getattr(services, service)(call(**{field: notification_id}))

    delete.assert_not_awaited()
    schedule.assert_not_called()
