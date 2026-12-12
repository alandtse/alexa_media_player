"""Regression tests for HTTP2 reconnect retry shutdown."""

import asyncio
from datetime import timedelta
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import (
    CONF_SCAN_INTERVAL,
    DATA_ALEXAMEDIA,
    DOMAIN,
)
from custom_components.alexa_media.runtime_data import AlexaRuntimeData

EMAIL = "user@example.com"
SCAN_INTERVAL = 60


class _StopSetup(BaseException):
    """Stop setup once the HTTP2 close callback has been captured."""


@pytest.fixture
async def http2_reconnect(hass):
    """Capture ``http2_close_handler`` from ``setup_alexa`` without Amazon calls."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: "password",
            CONF_URL: "amazon.com",
            CONF_SCAN_INTERVAL: SCAN_INTERVAL,
        },
        options={},
        unique_id=f"{EMAIL} - amazon.com",
    )
    entry.add_to_hass(hass)

    account = AlexaRuntimeData(config_entry=entry)
    account["login_obj"] = login = MagicMock()
    login.email = EMAIL
    login.url = "https://amazon.com"
    login.close_requested = False
    login.status = {"login_successful": True}
    login.session = SimpleNamespace(closed=False)
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    account["options"] = {}
    entry.runtime_data = account

    connections: list[dict] = []
    captured: dict = {}

    def fake_http2(*args, **kwargs):
        connections.append(kwargs)
        captured["close_callback"] = kwargs["close_callback"]

        async def async_run():
            raise RuntimeError("offline")

        return SimpleNamespace(async_run=async_run)

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", fake_http2),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
    ):
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)

        close_handler = captured["close_callback"]
        connections.clear()

        coordinator = MagicMock()
        coordinator.async_request_refresh = AsyncMock()
        coordinator.update_interval = timedelta(seconds=1)

        def reset_retry() -> None:
            account["http2"] = None
            account["http2error"] = 0
            account["http2_lastattempt"] = time.time() - 100
            account["coordinator"] = coordinator
            login.close_requested = False
            login.session.closed = False

        yield SimpleNamespace(
            hass=hass,
            entry=entry,
            account=account,
            login=login,
            coordinator=coordinator,
            connections=connections,
            close_handler=close_handler,
            reset_retry=reset_retry,
        )


def _runtime_snapshot(account) -> dict:
    return {
        key: account.get(key) for key in ("http2", "http2error", "http2_lastattempt")
    }


async def test_unload_while_reconnect_waiting_stops_later_retry_and_update(
    hass, http2_reconnect
):
    """Unload during a backoff sleep prevents any later reconnect or update."""
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    sleep_started = asyncio.Event()
    sleep_release = asyncio.Event()

    async def fake_sleep(delay):
        sleep_started.set()
        await sleep_release.wait()

    with patch.object(alexa_media, "asyncio", SimpleNamespace(sleep=fake_sleep)):
        reconnect = asyncio.create_task(http2_reconnect.close_handler())
        await sleep_started.wait()

        connections_at_sleep = len(connections)
        assert connections_at_sleep == 1

        hass.data[DATA_ALEXAMEDIA] = {"config_flows": {}}
        with (
            patch.object(alexa_media, "ALEXA_COMPONENTS", []),
            patch.object(alexa_media, "DEPENDENT_ALEXA_COMPONENTS", []),
            patch.object(alexa_media, "notify_async_unload_entry", AsyncMock()),
            patch.object(alexa_media, "async_dismiss_persistent_notification"),
            patch.object(
                hass.config_entries,
                "async_forward_entry_unload",
                AsyncMock(return_value=True),
            ),
        ):

            async def close_login():
                login.close_requested = True
                login.session.closed = True

            login.close.side_effect = close_login
            assert await alexa_media.async_unload_entry(hass, entry)

        entry.runtime_data = None

        connections_at_unload = len(connections)
        runtime_at_unload = _runtime_snapshot(account)
        refresh_at_unload = coordinator.async_request_refresh.await_count
        update_interval_at_unload = coordinator.update_interval

        sleep_release.set()
        await reconnect

    assert len(connections) == connections_at_unload
    assert _runtime_snapshot(account) == runtime_at_unload
    assert coordinator.async_request_refresh.await_count == refresh_at_unload
    assert coordinator.update_interval == update_interval_at_unload


async def test_reconnect_retries_continue_while_entry_remains_active(
    http2_reconnect,
):
    """An active entry keeps its bounded reconnect retries."""
    account = http2_reconnect.account
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    http2_reconnect.reset_retry()

    sleeps: list[int] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with patch.object(alexa_media, "asyncio", SimpleNamespace(sleep=fake_sleep)):
        await http2_reconnect.close_handler()

    assert len(sleeps) == 5
    assert len(connections) == 5
    assert account["http2error"] == 5
    assert coordinator.async_request_refresh.await_count == 1
    assert coordinator.update_interval == timedelta(seconds=SCAN_INTERVAL)
    assert http2_reconnect.login.close_requested is False
    assert http2_reconnect.entry.runtime_data is account
