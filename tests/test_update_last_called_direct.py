"""The update_last_called action reads history directly (issue #3767).

Routing the action through the push probe worker added the worker's debounce
and pacing (about 4-8 seconds) before Amazon was even asked, so TTS sent right
after the action went to the previously called Echo.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import DATA_ALEXAMEDIA

EMAIL = "user@example.com"
SERIAL = "ECHO_B"


def _login():
    login = MagicMock()
    login.email = EMAIL
    login.close_requested = False
    login.session.closed = False
    login.status = {"login_successful": True}
    return login


def _hass(trigger):
    hass = MagicMock()
    hass.data = {
        DATA_ALEXAMEDIA: {
            "accounts": {
                EMAIL: {
                    "last_called_api_lock": asyncio.Lock(),
                    "last_called_probe_trigger": trigger,
                    "last_called": {"serialNumber": "ECHO_A", "timestamp": 1},
                }
            }
        }
    }
    return hass


@pytest.mark.asyncio
async def test_direct_refresh_reads_history_without_the_probe_worker():
    """A direct refresh asks Amazon now and publishes the new device."""
    trigger = MagicMock()
    hass = _hass(trigger)
    latest = {"serialNumber": SERIAL, "timestamp": 2, "summary": "what time is it"}

    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=latest),
        ) as history,
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(
            hass, _login(), EMAIL, direct=True
        )

    trigger.assert_not_called()
    history.assert_awaited_once()
    account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    assert account["last_called"]["serialNumber"] == SERIAL
    dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_plain_refresh_still_hands_off_to_the_probe_worker():
    """Automatic refreshes keep the debounced probe path."""
    trigger = MagicMock()
    hass = _hass(trigger)

    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        await alexa_media._async_update_last_called_global(hass, _login(), EMAIL)

    trigger.assert_called_once_with("GLOBAL_REFRESH", None)
    history.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_last_called_action_uses_a_direct_refresh():
    """The callback registered for the action requests a direct refresh."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    captured = {}

    def _services(_hass, functions):
        captured.update(functions)
        services = MagicMock()
        services.register = AsyncMock()
        return services

    login = _login()
    with (
        patch.object(alexa_media, "AlexaMediaServices", side_effect=_services),
        patch.object(
            alexa_media,
            "async_get_integration",
            AsyncMock(return_value=MagicMock(version="0")),
        ),
        patch.object(
            alexa_media, "_async_update_last_called_global", AsyncMock()
        ) as update,
    ):
        await alexa_media.async_setup(hass, {})
        await captured["update_last_called"](login)

    update.assert_awaited_once_with(hass, login, EMAIL, direct=True)


@pytest.mark.asyncio
async def test_direct_refresh_waits_out_a_rate_limit_cooldown():
    """During a 429 cooldown the action hands off to the worker instead of asking."""
    trigger = MagicMock()
    hass = _hass(trigger)
    account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    account["last_called_probe_backoff_s"] = 30.0
    account["last_called_probe_next_allowed"] = alexa_media.time.monotonic() + 30.0

    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        await alexa_media._async_update_last_called_global(
            hass, _login(), EMAIL, direct=True
        )

    history.assert_not_awaited()
    trigger.assert_called_once_with("GLOBAL_REFRESH", None)


@pytest.mark.asyncio
async def test_direct_refresh_ignores_success_pacing():
    """Pacing after a successful read does not slow the action down."""
    trigger = MagicMock()
    hass = _hass(trigger)
    account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    account["last_called_probe_backoff_s"] = 0.0
    account["last_called_probe_next_allowed"] = alexa_media.time.monotonic() + 4.0
    latest = {"serialNumber": SERIAL, "timestamp": 2, "summary": "hi"}

    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=latest),
        ) as history,
        patch.object(alexa_media, "async_dispatcher_send"),
    ):
        await alexa_media._async_update_last_called_global(
            hass, _login(), EMAIL, direct=True
        )

    history.assert_awaited_once()
    trigger.assert_not_called()


@pytest.mark.asyncio
async def test_rate_limited_direct_refresh_schedules_a_backed_off_retry():
    """A 429 on the action starts the worker's backoff and queues a retry."""
    trigger = MagicMock()
    hass = _hass(trigger)
    account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    before = alexa_media.time.monotonic()

    with patch.object(
        alexa_media.AlexaAPI,
        "get_last_device_serial",
        AsyncMock(side_effect=alexa_media.AlexapyTooManyRequestsError("429")),
    ):
        await alexa_media._async_update_last_called_global(
            hass, _login(), EMAIL, direct=True
        )

    assert account["last_called_probe_backoff_s"] >= 30.0
    assert account["last_called_probe_next_allowed"] >= before + 30.0
    trigger.assert_called_once_with("GLOBAL_REFRESH", None)
    assert account["last_called"]["serialNumber"] == "ECHO_A"


@pytest.mark.asyncio
async def test_direct_refresh_rechecks_the_cooldown_after_waiting_for_the_lock():
    """A 429 the worker gets while the action waits for the lock still applies."""
    trigger = MagicMock()
    hass = _hass(trigger)
    account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    lock = account["last_called_api_lock"]

    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        # The worker holds the lock when the action starts.
        await lock.acquire()
        task = asyncio.create_task(
            alexa_media._async_update_last_called_global(
                hass, _login(), EMAIL, direct=True
            )
        )
        await asyncio.sleep(0)
        # The worker's read was rate limited before it let go of the lock.
        account["last_called_probe_backoff_s"] = 30.0
        account["last_called_probe_next_allowed"] = alexa_media.time.monotonic() + 30.0
        lock.release()
        await task

    history.assert_not_awaited()
    trigger.assert_called_once_with("GLOBAL_REFRESH", None)
