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
    """Capture the HTTP2 close callback from ``setup_alexa`` without Amazon calls."""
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
        captured["open_callback"] = kwargs["open_callback"]
        captured["close_callback"] = kwargs["close_callback"]
        captured["error_callback"] = kwargs["error_callback"]

        async def async_run():
            raise RuntimeError("offline")

        client = SimpleNamespace(async_run=async_run)
        captured["client"] = client
        return client

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", fake_http2),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
    ):
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)

        open_callback = captured["open_callback"]
        close_callback = captured["close_callback"]
        error_callback = captured["error_callback"]
        connections.clear()

        coordinator = MagicMock()
        coordinator.async_request_refresh = AsyncMock()
        coordinator.update_interval = timedelta(seconds=1)

        def reset_retry() -> None:
            account["http2"] = None
            account["http2error"] = 0
            account["http2_lastattempt"] = time.time() - 100
            account["http2_reconnect_tasks"] = set()
            account["coordinator"] = coordinator
            account["login_obj"] = login
            account.pop("http2_reconnect_stopped", None)
            entry.runtime_data = account
            login.close_requested = False
            login.session.closed = False

        yield SimpleNamespace(
            hass=hass,
            entry=entry,
            account=account,
            login=login,
            coordinator=coordinator,
            connections=connections,
            client=captured["client"],
            open_callback=open_callback,
            close_callback=close_callback,
            error_callback=error_callback,
            reset_retry=reset_retry,
        )


def _runtime_snapshot(account) -> dict:
    return {
        key: account.get(key) for key in ("http2", "http2error", "http2_lastattempt")
    }


def _reconnect_tasks(account) -> set:
    return set(account.get("http2_reconnect_tasks") or set())


def _single_reconnect_task(account):
    tasks = _reconnect_tasks(account)
    assert len(tasks) == 1
    return next(iter(tasks))


async def _drain_reconnect_tasks(account) -> None:
    """Await tracked reconnect handlers, including any spawned while closing."""
    for _ in range(20):
        await asyncio.sleep(0)
        tasks = _reconnect_tasks(account)
        if not tasks:
            return
        for task in tasks:
            await task
    raise AssertionError("reconnect tasks did not drain")


async def _unload_entry(hass, entry, login) -> None:
    """Run ``async_unload_entry`` with its platform/login calls stubbed."""
    hass.data[DATA_ALEXAMEDIA] = {"config_flows": {}}

    async def close_login():
        login.close_requested = True
        login.session.closed = True

    login.close.side_effect = close_login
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
        assert await alexa_media.async_unload_entry(hass, entry)


async def test_unload_while_reconnect_waiting_stops_later_retry_and_update(
    hass, http2_reconnect
):
    """Unload during a backoff sleep cancels the tracked reconnect task."""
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

    with patch.object(alexa_media, "_retry_sleep", fake_sleep):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await sleep_started.wait()
        reconnect = _single_reconnect_task(account)
        assert reconnect in _reconnect_tasks(account)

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

        # Unload cancels the tracked task instead of leaving the backoff
        # sleep running until the next ownership check.
        assert reconnect.done()
        assert reconnect.cancelled()
        assert _reconnect_tasks(account) == set()

        connections_at_unload = len(connections)
        runtime_at_unload = _runtime_snapshot(account)
        refresh_at_unload = coordinator.async_request_refresh.await_count
        update_interval_at_unload = coordinator.update_interval

        sleep_release.set()
        await scheduled

    assert len(connections) == connections_at_unload
    assert _runtime_snapshot(account) == runtime_at_unload
    assert coordinator.async_request_refresh.await_count == refresh_at_unload
    assert coordinator.update_interval == update_interval_at_unload


@pytest.mark.parametrize(
    "detach",
    ["login_obj_replaced", "runtime_data_detached"],
)
async def test_detaching_ownership_during_backoff_stops_retry_and_update(
    http2_reconnect,
    detach,
):
    """Each ownership identity check stops retries on its own.

    The original login stays open (``close_requested`` remains False), so
    only the detached identity can stop the handler after the backoff.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()
    assert login.close_requested is False
    assert account["login_obj"] is login
    assert entry.runtime_data is account

    sleep_started = asyncio.Event()
    sleep_release = asyncio.Event()

    async def fake_sleep(delay):
        sleep_started.set()
        await sleep_release.wait()

    with patch.object(alexa_media, "_retry_sleep", fake_sleep):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await sleep_started.wait()
        reconnect = _single_reconnect_task(account)
        assert len(connections) == 1

        if detach == "login_obj_replaced":
            account["login_obj"] = MagicMock()
            assert account["login_obj"] is not login
            assert entry.runtime_data is account
        else:
            entry.runtime_data = None
            assert account["login_obj"] is login
        # The original login remains open in both cases.
        assert login.close_requested is False

        connections_at_detach = len(connections)
        runtime_at_detach = _runtime_snapshot(account)
        refresh_at_detach = coordinator.async_request_refresh.await_count
        update_interval_at_detach = coordinator.update_interval

        sleep_release.set()
        await reconnect
        await scheduled

    assert len(connections) == connections_at_detach
    assert _runtime_snapshot(account) == runtime_at_detach
    assert coordinator.async_request_refresh.await_count == refresh_at_detach == 0
    assert coordinator.update_interval == update_interval_at_detach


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

    with patch.object(alexa_media, "_retry_sleep", fake_sleep):
        await http2_reconnect.close_callback()
        reconnect = _single_reconnect_task(account)
        await reconnect

    assert reconnect.done()
    assert not reconnect.cancelled()
    assert len(sleeps) == 5
    assert len(connections) == 5
    assert account["http2error"] == 5
    assert coordinator.async_request_refresh.await_count == 1
    assert coordinator.update_interval == timedelta(seconds=SCAN_INTERVAL)
    assert http2_reconnect.login.close_requested is False
    assert http2_reconnect.entry.runtime_data is account


@pytest.mark.parametrize(
    "stop_reason",
    ["close_requested", "runtime_data_detached"],
)
async def test_close_handler_clears_http2_before_stopping(
    http2_reconnect,
    stop_reason,
):
    """The closed client is cleared even on the unload/detach early returns."""
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    closed_client = http2_reconnect.client
    account["http2"] = closed_client
    assert account["http2"] is closed_client

    if stop_reason == "close_requested":
        login.close_requested = True
    else:
        entry.runtime_data = None

    await http2_reconnect.close_callback()
    for reconnect in _reconnect_tasks(account):
        await reconnect

    assert account["http2"] is None
    assert len(connections) == 0
    assert coordinator.async_request_refresh.await_count == 0
    await asyncio.sleep(0)
    assert _reconnect_tasks(account) == set()


async def test_replaced_login_close_keeps_replacement_client(http2_reconnect):
    """A close from the replaced login must not clear the replacement client.

    After reauth, ``setup_alexa`` stores the new login's client while an old
    reconnect attempt may still close. That close callback belongs to the old
    login and must leave the shared slot alone.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    http2_reconnect.reset_retry()

    replacement_login = MagicMock()
    replacement_login.email = EMAIL
    replacement_client = SimpleNamespace(name="replacement-client")
    account["login_obj"] = replacement_login
    account["http2"] = replacement_client

    await http2_reconnect.close_callback()
    for reconnect in _reconnect_tasks(account):
        await reconnect

    assert login.close_requested is False
    assert account["login_obj"] is replacement_login
    assert account["http2"] is replacement_client
    assert len(connections) == 0
    assert coordinator.async_request_refresh.await_count == 0


async def test_delayed_handler_keeps_newer_same_login_client(
    hass,
    http2_reconnect,
):
    """A delayed handler must not clear a newer client for the same login.

    The close callback is bound to the client created by ``http2_connect()``;
    a concurrent setup/reconnect stores a newer live client before the
    delayed handler runs. Clearing then would drop the newer client's
    reference.
    """
    account = http2_reconnect.account
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    http2_reconnect.reset_retry()

    closed_client = http2_reconnect.client
    newer_client = SimpleNamespace(name="newer-client")
    account["http2"] = closed_client

    release = asyncio.Event()
    real_create_task = hass.async_create_background_task

    def gated_create_task(coro, name, *args, **kwargs):
        async def gate():
            await release.wait()
            return await coro

        return real_create_task(gate(), name)

    with patch.object(hass, "async_create_background_task", gated_create_task):
        await http2_reconnect.close_callback()
    handler = _single_reconnect_task(account)
    assert not handler.done()

    account["http2"] = newer_client
    release.set()
    await handler

    assert account["http2"] is newer_client
    assert len(connections) == 0
    assert coordinator.async_request_refresh.await_count == 1


async def test_delayed_close_callback_keeps_newer_same_login_client(
    http2_reconnect,
):
    """A close callback delayed until after replacement must keep the new client.

    Regression: ``_schedule_http2_close_handler`` previously read
    ``account_data.get("http2")`` when the callback ran instead of binding
    the callback to the client created by ``http2_connect()``. If setup or
    another reconnect stored client B for the same login before client A's
    close callback executed, the callback captured B and cleared B's slot.
    """
    account = http2_reconnect.account
    coordinator = http2_reconnect.coordinator
    connections = http2_reconnect.connections
    http2_reconnect.reset_retry()

    newer_client = SimpleNamespace(name="newer-client")
    account["http2"] = newer_client

    # Client A's close callback runs only after client B is already stored.
    await http2_reconnect.close_callback()
    await _drain_reconnect_tasks(account)

    assert account["http2"] is newer_client
    assert len(connections) == 0
    assert coordinator.async_request_refresh.await_count == 1


async def test_error_from_replaced_login_keeps_replacement_client(
    http2_reconnect,
):
    """A late error from the replaced login leaves the replacement untouched.

    It must not clear the replacement client slot or increment the shared
    error count that now belongs to the replacement login.
    """
    account = http2_reconnect.account
    http2_reconnect.reset_retry()

    own_client = SimpleNamespace(name="own-client")
    account["http2"] = own_client
    account["http2error"] = 1
    await http2_reconnect.error_callback("boom")
    assert account["http2"] is None
    assert account["http2error"] == 2

    replacement_login = MagicMock()
    replacement_login.email = EMAIL
    replacement_client = SimpleNamespace(name="replacement-client")
    account["login_obj"] = replacement_login
    account["http2"] = replacement_client
    account["http2error"] = 2

    await http2_reconnect.error_callback("boom")

    assert account["login_obj"] is replacement_login
    assert account["http2"] is replacement_client
    assert account["http2error"] == 2


async def test_close_callback_during_retire_starts_no_reconnect_handler(
    hass,
    http2_reconnect,
):
    """A close racing with entry removal must not spawn a handler.

    ``_retire_runtime_account`` snapshots its reconnect tasks before
    awaiting ``login.close()``; a stream closing during that await must be
    blocked by the same stopped flag unload sets, not scheduled after the
    snapshot.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    live_client = SimpleNamespace(name="live-client")
    account["http2"] = live_client
    fired = False

    async def close_during_retire():
        nonlocal fired
        fired = True
        await http2_reconnect.close_callback()

    login.close.side_effect = close_during_retire

    await alexa_media._retire_runtime_account(hass, EMAIL, entry)

    assert fired is True
    assert entry.runtime_data is None
    assert account["http2_reconnect_stopped"] is True
    assert _reconnect_tasks(account) == set()
    assert len(connections) == 0

    await http2_reconnect.close_callback()
    await asyncio.sleep(0)
    assert _reconnect_tasks(account) == set()
    assert len(connections) == 0


async def test_close_callback_during_unload_starts_no_reconnect_handler(
    hass,
    http2_reconnect,
):
    """A close racing with unload must not spawn a handler after the snapshot.

    Unload takes its reconnect-task snapshot and then awaits the platform
    unload. A stream that closes during that await used to schedule a new
    handler that was absent from the snapshot and could survive unload.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    live_client = SimpleNamespace(name="live-client")
    account["http2"] = live_client
    fired = False

    async def close_during_unload():
        nonlocal fired
        fired = True
        await http2_reconnect.close_callback()

    async def fake_sleep(delay):
        return None

    login.save_cookiefile.side_effect = close_during_unload

    with patch.object(alexa_media, "_retry_sleep", fake_sleep):
        await _unload_entry(hass, entry, login)

        assert fired is True
        assert account["http2_reconnect_stopped"] is True
        assert _reconnect_tasks(account) == set()
        assert len(connections) == 0
        assert account["http2"] is live_client

        # A late close callback after unload returns is ignored as well.
        await http2_reconnect.close_callback()
        await asyncio.sleep(0)
        assert _reconnect_tasks(account) == set()
        assert len(connections) == 0


@pytest.mark.parametrize(
    "detach",
    ["login_obj_replaced", "runtime_data_detached"],
)
async def test_new_client_closed_when_ownership_lost_during_connect(
    http2_reconnect,
    detach,
):
    """A client that connects after ownership changed is closed, not leaked.

    Ownership is changed while ``async_run()`` is suspended; when the connect
    then succeeds the handler must call ``on_close()`` on the new client
    instead of dropping it, and the close callback that schedules must not
    reconnect the superseded login.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    run_started = asyncio.Event()
    run_release = asyncio.Event()
    clients: list = []

    def make_client(*args, **kwargs):
        close_callback = kwargs["close_callback"]

        async def async_run():
            run_started.set()
            await run_release.wait()

        def on_close():
            # Faithful to AlexaPy: on_close schedules the close callback.
            asyncio.create_task(close_callback())

        client = SimpleNamespace(
            async_run=async_run,
            on_close=MagicMock(side_effect=on_close),
        )
        clients.append(client)
        return client

    sleeps: list = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "_retry_sleep", fake_sleep),
    ):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await run_started.wait()
        assert len(clients) == 1

        if detach == "login_obj_replaced":
            account["login_obj"] = MagicMock()
            assert account["login_obj"] is not login
            assert entry.runtime_data is account
        else:
            entry.runtime_data = None
            assert account["login_obj"] is login
        assert login.close_requested is False

        run_release.set()
        await _drain_reconnect_tasks(account)
        await scheduled

    assert clients[0].on_close.call_count == 1
    assert account["http2"] is None
    assert account["http2"] is not clients[0]
    # The on_close-scheduled handler stopped at the ownership check.
    assert len(clients) == 1
    assert sleeps == []
    assert coordinator.async_request_refresh.await_count == 0


async def test_second_close_callback_keeps_sleeping_task_tracked_for_unload(
    hass,
    http2_reconnect,
):
    """A second close callback must not lose the sleeping first handler.

    AlexaPy schedules the close callback again for a failed attempt while
    the first handler is in its backoff sleep; that second (cooldown-guarded)
    task used to clear the single tracking slot, leaving the sleeping task
    uncancellable by unload.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    connections = http2_reconnect.connections
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    sleep_started = asyncio.Event()
    sleep_release = asyncio.Event()

    async def fake_sleep(delay):
        sleep_started.set()
        await sleep_release.wait()

    with patch.object(alexa_media, "_retry_sleep", fake_sleep):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await sleep_started.wait()
        original = _single_reconnect_task(account)
        assert len(connections) == 1

        second_scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await second_scheduled
        for task in [t for t in _reconnect_tasks(account) if t is not original]:
            await task
        await asyncio.sleep(0)

        # The finished second task discarded only itself.
        assert _reconnect_tasks(account) == {original}
        assert not original.done()

        await _unload_entry(hass, entry, login)

        assert original.done()
        assert original.cancelled()
        assert _reconnect_tasks(account) == set()
        sleep_release.set()
        await scheduled

    assert len(connections) == 1


async def test_close_callback_during_refresh_is_not_ignored(
    http2_reconnect,
):
    """A drop while a successful handler awaits refresh still reconnects.

    The close callback must be spawned even though the first handler is
    unfinished (still in ``async_request_refresh()``); ignoring it solely
    because a task exists would lose the reconnect.
    """
    account = http2_reconnect.account
    coordinator = http2_reconnect.coordinator
    http2_reconnect.reset_retry()

    clients: list = []

    def make_client(*args, **kwargs):
        async def async_run():
            return None

        client = SimpleNamespace(
            async_run=async_run,
            on_close=MagicMock(),
            close_callback=kwargs["close_callback"],
        )
        clients.append(client)
        return client

    refresh_started = asyncio.Event()
    refresh_release = asyncio.Event()
    refresh_calls = 0

    async def fake_refresh():
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            refresh_started.set()
            await refresh_release.wait()

    coordinator.async_request_refresh = AsyncMock(side_effect=fake_refresh)

    sleeps: list = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "_retry_sleep", fake_sleep),
    ):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await refresh_started.wait()
        first = _single_reconnect_task(account)
        assert len(clients) == 1

        # Simulate the stream dropping after the cooldown window, while the
        # first handler is still awaiting the coordinator refresh.
        account["http2_lastattempt"] = time.time() - 100
        second_scheduled = asyncio.create_task(clients[0].close_callback())
        await second_scheduled
        for task in [t for t in _reconnect_tasks(account) if t is not first]:
            await task
        await asyncio.sleep(0)

        assert len(clients) == 2
        assert not first.done()
        assert first in _reconnect_tasks(account)

        refresh_release.set()
        await first
        await scheduled
        await _drain_reconnect_tasks(account)

    assert coordinator.async_request_refresh.await_count == 2
    assert account["http2"] is clients[1]
    assert sleeps == []
    assert _reconnect_tasks(account) == set()


async def test_unload_during_http2_connect_cancels_without_retry(
    hass,
    http2_reconnect,
):
    """Cancelling during ``async_run()`` stops the handler immediately.

    Regression: ``http2_connect()`` swallowed ``CancelledError`` in its broad
    ``except BaseException`` handler and returned ``None``, so unload awaited
    the handler through its whole retry loop instead of the task stopping.
    """
    account = http2_reconnect.account
    login = http2_reconnect.login
    coordinator = http2_reconnect.coordinator
    entry = http2_reconnect.entry
    http2_reconnect.reset_retry()

    run_started = asyncio.Event()
    clients: list = []

    def make_client(*args, **kwargs):
        async def async_run():
            run_started.set()
            await asyncio.Event().wait()

        # A cleanup failure (e.g. a closing loop) must not mask the
        # cancellation being propagated to the handler task.
        client = SimpleNamespace(
            async_run=async_run,
            on_close=MagicMock(side_effect=RuntimeError("loop closed")),
        )
        clients.append(client)
        return client

    sleeps: list = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "_retry_sleep", fake_sleep),
    ):
        scheduled = asyncio.create_task(http2_reconnect.close_callback())
        await run_started.wait()
        handler = _single_reconnect_task(account)

        await asyncio.wait_for(_unload_entry(hass, entry, login), timeout=5)

        assert handler.done()
        assert handler.cancelled()
        assert _reconnect_tasks(account) == set()
        await scheduled

    assert len(clients) == 1
    assert clients[0].on_close.call_count == 1
    assert sleeps == []
    assert account["http2error"] == 0
    assert coordinator.async_request_refresh.await_count == 0


async def test_setup_task_cancelled_during_http2_connect_starts_no_reconnect(hass):
    """Cancelling the setup task closes its client without scheduling a reconnect.

    Regression: cleanup of the abandoned client fired its close callback,
    which started a reconnect task that opened a live stream and could
    overlap a later setup retry.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: EMAIL,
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
    account["options"] = {}
    entry.runtime_data = account

    run_started = asyncio.Event()
    clients: list[SimpleNamespace] = []
    streams: list[asyncio.Task] = []
    close_callbacks: list[asyncio.Task] = []

    def make_client(*args, **kwargs):
        close_callback = kwargs["close_callback"]
        client = SimpleNamespace()

        async def async_run():
            # Mirror AlexaPy: the stream task outlives a cancelled waiter.
            streams.append(asyncio.create_task(asyncio.Event().wait()))
            run_started.set()
            await asyncio.Event().wait()

        def on_close(_future=None):
            # Mirror AlexaPy: cancel the stream and schedule close_callback().
            for stream in streams:
                stream.cancel()
            close_callbacks.append(asyncio.create_task(close_callback()))

        client.async_run = async_run
        client.on_close = MagicMock(side_effect=on_close)
        clients.append(client)
        return client

    sleeps: list = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "_retry_sleep", fake_sleep),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
    ):
        setup_task = asyncio.create_task(alexa_media.setup_alexa(hass, entry, login))
        await asyncio.wait_for(run_started.wait(), timeout=5)

        setup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await setup_task

        assert len(close_callbacks) == 1
        await asyncio.gather(*close_callbacks)
        for _ in range(5):
            await asyncio.sleep(0)

        assert _reconnect_tasks(account) == set()

    assert not account.get("http2_reconnect_stopped")
    assert len(clients) == 1
    assert clients[0].on_close.call_count == 1
    assert all(stream.done() for stream in streams)
    assert sleeps == []


async def test_client_self_cancelled_error_during_setup_falls_back_to_polling(hass):
    """An internal CancelledError from AlexaPy (e.g. 401/403) does not abort setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: EMAIL,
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
    account["options"] = {}
    entry.runtime_data = account

    clients: list[SimpleNamespace] = []

    def make_client(*args, **kwargs):
        async def async_run():
            # Simulate AlexaPy cancelling its internal stream task on 401/403
            # without cancelling the owning Home Assistant setup task.
            raise asyncio.CancelledError("push server returned 403")

        client = SimpleNamespace(async_run=async_run, on_close=MagicMock())
        clients.append(client)
        return client

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "AlexaMediaCoordinator", side_effect=_StopSetup),
    ):
        # Reaching AlexaMediaCoordinator proves setup continued into polling
        # instead of aborting on the client-originated CancelledError.
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)

    assert len(clients) == 1
    assert clients[0].on_close.call_count == 1
    assert account["http2"] is None


async def test_client_self_cancelled_error_during_reconnect_continues_retries(
    http2_reconnect,
):
    """An internal CancelledError from AlexaPy counts as a failed retry, not unload."""
    account = http2_reconnect.account
    coordinator = http2_reconnect.coordinator
    http2_reconnect.reset_retry()

    clients: list[SimpleNamespace] = []

    def make_client(*args, **kwargs):
        async def async_run():
            raise asyncio.CancelledError("push server returned 401")

        client = SimpleNamespace(async_run=async_run, on_close=MagicMock())
        clients.append(client)
        return client

    sleeps: list[int] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(alexa_media, "HTTP2EchoClient", make_client),
        patch.object(alexa_media, "_retry_sleep", fake_sleep),
    ):
        await http2_reconnect.close_callback()
        handler = _single_reconnect_task(account)
        await handler

    assert handler.done()
    assert not handler.cancelled()
    assert len(clients) == 5
    assert all(client.on_close.call_count == 1 for client in clients)
    assert len(sleeps) == 5
    assert account["http2error"] == 5
    assert coordinator.async_request_refresh.await_count == 1
    assert coordinator.update_interval == timedelta(seconds=SCAN_INTERVAL)


async def test_open_handler_from_replaced_login_preserves_retry_state(http2_reconnect):
    """A late open callback from a replaced login must not reset retry state."""
    account = http2_reconnect.account
    http2_reconnect.reset_retry()

    replacement_login = MagicMock()
    replacement_login.email = EMAIL
    account["login_obj"] = replacement_login
    account["http2error"] = 3
    account["http2_lastattempt"] = 12345.0

    await http2_reconnect.open_callback()

    assert account["http2error"] == 3
    assert account["http2_lastattempt"] == 12345.0
