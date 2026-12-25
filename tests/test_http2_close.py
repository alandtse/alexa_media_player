"""The HTTP2 push close handler that ``setup_alexa`` builds."""

import asyncio
from datetime import timedelta
import time
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy.errors import AlexapyConnectionError
from homeassistant.const import CONF_EMAIL
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from runtime_test_helpers import install_account

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.todo import (
    LISTS_SCAN_INTERVAL,
    LISTS_SCAN_INTERVAL_WITHOUT_PUSH,
    AlexaListsCoordinator,
)

EMAIL = "user@example.com"


class _StopSetup(BaseException):
    """Abort setup_alexa once the push connection has been opened."""


@pytest.fixture
async def push(hass):
    """Run setup_alexa up to the push connection; return the account and client."""
    login = MagicMock()
    login.email = EMAIL
    login.close_requested = False
    login.session.closed = False
    login.status = {"login_successful": True}

    account = {
        "entities": {"media_player": {}},
        "devices": {"media_player": {}},
        "http2": None,
        "http2error": 0,
        "http2_lastattempt": 0,
    }
    account = install_account(hass, EMAIL, account)

    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL}
    entry.options = {}

    client = MagicMock()
    client.return_value.async_run = AsyncMock()
    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", client),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
    ):
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)
        try:
            yield account, client
        finally:
            task = account.get("last_called_probe_task")
            if task and not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task


@pytest.fixture
async def lists(hass, push):
    """Add the real list coordinator, polling at the interval with push."""
    account, _client = push
    login = MagicMock(email=EMAIL, url="amazon.com", status={"login_successful": True})
    account["login_obj"] = login
    account["http2"] = MagicMock()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    entry.add_to_hass(hass)
    api = MagicMock()
    api.get_lists = AsyncMock(return_value=[])
    with patch("custom_components.alexa_media.todo.AlexaAPI", api):
        coordinator = AlexaListsCoordinator(hass, entry)
        await coordinator.async_refresh()
        unsub = coordinator.async_add_listener(lambda: None)
        account["alexa_lists"] = coordinator
        assert coordinator.update_interval == LISTS_SCAN_INTERVAL
        api.get_lists.reset_mock()
        yield coordinator, api
        unsub()


def _close_handler(push):
    return push[1].call_args.kwargs["close_callback"]


async def _advance(hass, freezer, minutes):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_push_close_polls_the_lists_within_5_minutes(hass, freezer, push, lists):
    """A dropped push connection brings the next list poll forward.

    Regression for #3807: the lists set their poll interval only after a read,
    so the poll scheduled while push was up stayed up to 15 minutes away.
    """
    coordinator, api = lists
    # A reconnect was just attempted, so the handler returns before reconnecting.
    push[0]["http2_lastattempt"] = time.time()

    await _close_handler(push)()

    assert push[0]["http2"] is None
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH
    # Rescheduling reads nothing by itself.
    api.get_lists.assert_not_awaited()
    await _advance(hass, freezer, 5.1)
    api.get_lists.assert_awaited_once()


async def test_polls_stay_short_when_the_read_after_a_push_close_fails(
    hass, freezer, push, lists
):
    """A failed read while push is down keeps the interval without push."""
    coordinator, api = lists
    push[0]["http2_lastattempt"] = time.time()
    await _close_handler(push)()
    api.get_lists.side_effect = AlexapyConnectionError("offline")

    await _advance(hass, freezer, 5.1)

    api.get_lists.assert_awaited_once()
    assert not coordinator.last_update_success
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH
    await _advance(hass, freezer, 5.1)
    assert api.get_lists.await_count == 2


async def test_repeated_push_closes_do_not_delay_the_list_poll(
    hass, freezer, push, lists
):
    """A second close before the poll keeps the poll the first close set."""
    _coordinator, api = lists
    push[0]["http2_lastattempt"] = time.time()
    await _close_handler(push)()
    await _advance(hass, freezer, 3)
    push[0]["http2_lastattempt"] = time.time()

    await _close_handler(push)()

    # 5.1 minutes after the first close.
    await _advance(hass, freezer, 2.1)
    api.get_lists.assert_awaited_once()


async def test_requested_close_leaves_the_list_poll_alone(hass, freezer, push, lists):
    """Closing the connection on purpose (unload) does not touch the lists."""
    coordinator, api = lists
    push[1].call_args.args[0].close_requested = True

    await _close_handler(push)()

    assert coordinator.update_interval == LISTS_SCAN_INTERVAL
    await _advance(hass, freezer, 5.1)
    api.get_lists.assert_not_awaited()
