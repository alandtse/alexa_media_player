"""Worker-level tests for the last_called probe.

These run the real probe worker that ``setup_alexa`` builds, with the Amazon
history calls replaced, and count the history requests it makes.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_EMAIL
import pytest
from runtime_test_helpers import install_account

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import DATA_ALEXAMEDIA

EMAIL = "user@example.com"
ECHO = "ECHO_A"
SONOS = "SONOS"
CUSTOMER = "CUSTOMER"
PUSH = "PUSH_VOLUME_CHANGE"


class _StopSetup(BaseException):
    """Abort setup_alexa once the probe worker has been initialised."""


def _record(serial, ts, summary):
    return {
        "deviceSerialNumber": serial,
        "creationTimestamp": ts,
        "description": {"summary": summary},
        "alexaResponse": None,
        "utteranceType": "GENERAL",
    }


async def _wait_for(condition, timeout=3.0):
    """Wait until condition() is true; fail the test if it never is."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


async def _settle(account, history, quiet=0.4):
    """Wait until the worker has stopped making history requests."""
    seen = -1
    while seen != history.await_count or account["last_called_probe_event"].is_set():
        seen = history.await_count
        await asyncio.sleep(quiet)


@pytest.fixture
async def probe(hass):
    """Build the real probe worker for one account and hand back its parts."""
    login = MagicMock()
    login.email = EMAIL
    login.close_requested = False
    login.session.closed = False
    login.status = {"login_successful": True}

    account = {
        "entities": {"media_player": {ECHO: MagicMock(), SONOS: MagicMock()}},
        "devices": {"media_player": {}},
        "http2": None,
    }
    account = install_account(hass, EMAIL, account)

    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL}
    entry.options = {}

    history = AsyncMock(return_value=[])
    last_device = AsyncMock(return_value=None)
    stored = MagicMock()

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        # No push connection is opened, and setup stops at the first step after
        # the worker exists: building the coordinator.
        patch.object(alexa_media, "HTTP2EchoClient", side_effect=RuntimeError),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
        patch.object(alexa_media, "LAST_CALLED_DEBOUNCE_S", 0.0),
        patch.object(alexa_media, "LAST_CALLED_RETRY_DELAY_S", 0.0),
        patch.object(alexa_media, "LAST_CALLED_SUCCESS_PACE_S", 0.0),
        patch.object(alexa_media.AlexaAPI, "get_customer_history_records", history),
        patch.object(alexa_media.AlexaAPI, "get_last_device_serial", last_device),
        patch.object(alexa_media, "_store_and_dispatch_last_called", stored),
    ):
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)
        assert callable(account["last_called_probe_trigger"])
        try:
            yield account, history, last_device, stored
        finally:
            task = account.get("last_called_probe_task")
            if task and not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task


def _push(account, serial, ts):
    """Queue a push hint and wake the worker, as the http2 handler does."""
    alexa_media._queue_last_called_activity(
        account,
        device_serial=serial,
        customer_id=CUSTOMER,
        activity_ts=ts,
        command=PUSH,
    )
    account["last_called_probe_trigger"](PUSH, ts)


async def test_push_during_history_request_gets_its_own_probe(probe):
    """A second push that lands mid-request must be probed, not dropped.

    Regression for review of #3783. The first request sees only a Sonos record
    that supersedes the old Echo hint. The Echo is pushed again while that
    request is in flight, so the worker must ask the history again and resolve
    the Echo from the second answer.
    """
    account, history, _last_device, stored = probe

    async def first_then_second(*_args, **_kwargs):
        if history.await_count == 1:
            _push(account, ECHO, 1_120_000)
            return [_record(SONOS, 1_060_000, "alexa check the washing")]
        return [
            _record(ECHO, 1_120_500, "what time is it"),
            _record(SONOS, 1_060_000, "alexa check the washing"),
        ]

    history.side_effect = first_then_second

    _push(account, ECHO, 1_000_000)
    await _wait_for(lambda: stored.call_count == 1)
    await _settle(account, history)

    assert history.await_count == 2
    assert stored.call_args.args[2]["serialNumber"] == ECHO
    assert stored.call_args.args[2]["timestamp"] == 1_120_500
    assert account["last_called_activity_queue"] == []


async def test_superseded_hint_without_second_push_is_not_retried(probe):
    """The same sequence without the second push makes one request and stops."""
    account, history, last_device, stored = probe
    history.return_value = [_record(SONOS, 1_060_000, "alexa check the washing")]

    _push(account, ECHO, 1_000_000)
    await _wait_for(lambda: history.await_count == 1)
    await _settle(account, history)

    assert history.await_count == 1
    assert account["last_called_activity_queue"] == []
    last_device.assert_not_awaited()
    stored.assert_not_called()


async def test_hint_still_ahead_of_history_is_retried(probe):
    """A hint the history has not caught up with keeps its three attempts."""
    account, history, _last_device, stored = probe
    history.return_value = [_record(SONOS, 940_000, "alexa check the washing")]

    _push(account, ECHO, 1_000_000)
    await _wait_for(lambda: history.await_count == 3)
    await _settle(account, history)

    assert history.await_count == 3
    assert [item["serial"] for item in account["last_called_activity_queue"]] == [ECHO]
    stored.assert_not_called()


async def test_manual_refresh_skips_retries_for_a_superseded_hint(probe):
    """Regression for #3782: a refresh behind a stale hint reads once.

    An unhinted device (a Sonos) has the newest voice record. The stale Echo
    hint must not cost the refresh two more history requests.
    """
    account, history, last_device, stored = probe
    newest = {
        "serialNumber": SONOS,
        "timestamp": 1_060_000,
        "summary": "alexa check the washing",
        "response": None,
    }
    history.return_value = [_record(SONOS, 1_060_000, "alexa check the washing")]
    last_device.return_value = newest
    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id=CUSTOMER,
        activity_ts=1_000_000,
        command=PUSH,
    )

    account["last_called_probe_trigger"]("GLOBAL_REFRESH", None)
    await _wait_for(lambda: stored.call_count == 1)
    await _settle(account, history)

    assert history.await_count == 1
    assert last_device.await_count == 1
    assert stored.call_args.args[2] == newest
    assert account["last_called_activity_queue"] == []
