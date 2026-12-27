"""Regression tests for direct last-called history refreshes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy.errors import AlexapyTooManyRequestsError
import pytest
from runtime_test_helpers import install_account

import custom_components.alexa_media as alexa_media

EMAIL = "user@example.com"
LATEST = {
    "serialNumber": "ECHO_B",
    "timestamp": 1_780_000_001_000,
    "summary": "what time is it",
}


@pytest.fixture
def last_called_account():
    """Set up one active account with a probe trigger and an older result."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com", close_requested=False)
    login.session.closed = False
    login.status = {"login_successful": True}
    account = install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "last_called_api_lock": asyncio.Lock(),
            "last_called_probe_trigger": MagicMock(),
            "last_called": {
                **LATEST,
                "timestamp": LATEST["timestamp"] - 1000,
                "serialNumber": "ECHO_A",
            },
            "last_called_customer_history_ts": LATEST["timestamp"] - 1000,
        },
    )
    return hass, login, account


@pytest.mark.asyncio
async def test_direct_refresh_keeps_change_only_dispatch(last_called_account):
    """A direct read skips probe pacing and publishes each changed result once."""
    hass, login, account = last_called_account
    watermark = account["last_called_customer_history_ts"]
    account["last_called_probe_next_allowed"] = alexa_media.time.monotonic() + 30
    stale = {**LATEST, "timestamp": watermark}
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(side_effect=[LATEST, LATEST, stale]),
        ) as history,
        patch(
            "custom_components.alexa_media.last_called.async_dispatcher_send"
        ) as dispatch,
    ):
        for _ in range(3):
            await alexa_media.refresh_last_called(hass, login, EMAIL)

    assert history.await_count == 3
    assert account["last_called"] == LATEST
    assert account["last_called_customer_history_ts"] == watermark
    account["last_called_probe_trigger"].assert_not_called()
    dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_direct_refresh_runs_the_dnd_follow_up(last_called_account):
    """A direct read hands its result to the account's DND refresh."""
    hass, login, account = last_called_account
    refresh_dnd = AsyncMock()
    account["refresh_dnd_for_last_called"] = refresh_dnd
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=LATEST),
        ),
        patch("custom_components.alexa_media.last_called.async_dispatcher_send"),
    ):
        await alexa_media.refresh_last_called(hass, login, EMAIL)

    refresh_dnd.assert_awaited_once_with(login, LATEST)


@pytest.mark.asyncio
async def test_429_is_visible_to_refresh_waiting_for_history_lock(last_called_account):
    """A waiting refresh observes a 429 before acquiring the shared history lock."""
    hass, login, account = last_called_account
    started = asyncio.Event()
    release = asyncio.Event()

    async def rate_limited(_login, *, retry_on_429):
        assert not retry_on_429
        started.set()
        await release.wait()
        raise AlexapyTooManyRequestsError("rate limited")

    with patch.object(
        alexa_media.AlexaAPI,
        "get_last_device_serial",
        AsyncMock(side_effect=rate_limited),
    ) as history:
        first = asyncio.create_task(alexa_media.refresh_last_called(hass, login, EMAIL))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(
            alexa_media.refresh_last_called(hass, login, EMAIL)
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    history.assert_awaited_once_with(login, retry_on_429=False)
    assert account["activity_backoff_until"] > alexa_media.time.monotonic()
    account["last_called_probe_trigger"].assert_not_called()


@pytest.mark.asyncio
async def test_direct_refresh_discards_result_from_replaced_login(last_called_account):
    """An old session cannot publish activity after the account login changes."""
    hass, login, account = last_called_account

    async def refresh(_login, *, retry_on_429):
        assert not retry_on_429
        account["login_obj"] = MagicMock()
        return LATEST

    with (
        patch.object(alexa_media.AlexaAPI, "get_last_device_serial", refresh),
        patch(
            "custom_components.alexa_media.last_called.async_dispatcher_send"
        ) as dispatch,
    ):
        await alexa_media.refresh_last_called(hass, login, EMAIL)

    assert account["last_called"]["serialNumber"] == "ECHO_A"
    dispatch.assert_not_called()
