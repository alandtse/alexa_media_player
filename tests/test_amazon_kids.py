"""Regression tests for shared Amazon Kids polling and initialization."""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, call, patch

from alexapy import AlexapyLoginError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.amazon_kids import (
    KIDS_SCAN_INTERVAL,
    AmazonKidsState,
)


async def drain_refreshes(state):
    """Wait for scheduled refreshes, including their completion callbacks."""
    if state._refresh_tasks:
        await asyncio.wait_for(asyncio.gather(*state._refresh_tasks), 1)


@pytest.fixture(params=[False, True], ids=["scheduled", "eager"])
def kids(request):
    """Provide shared state with mocked API calls and timer registration."""
    with (
        patch("custom_components.alexa_media.amazon_kids.AlexaAPI") as api,
        patch(
            "custom_components.alexa_media.amazon_kids.async_track_time_interval"
        ) as timer,
    ):
        api.supports_child_profiles = AsyncMock(return_value=True)
        api.get_child_profiles = AsyncMock(return_value=[])
        api.get_child_mode = AsyncMock(return_value=False)
        api.get_device_child = AsyncMock(return_value="child-id")
        state = AmazonKidsState(MagicMock(), MagicMock(email="test@example.com"))
        state.hass.async_create_background_task.side_effect = (
            lambda coro, name: asyncio.Task(
                coro,
                name=name,
                loop=asyncio.get_running_loop(),
                eager_start=request.param,
            )
        )
        yield state, api, timer
        state.async_stop()


@pytest.mark.asyncio
async def test_start_initializes_late_device_only(kids):
    """A device registered after a completed refresh need not wait for a poll."""
    state, api, timer = kids
    listener = MagicMock()
    state.async_add_listener(listener)
    state.track("A", "echo")
    await state.async_start()
    await drain_refreshes(state)
    state.track("B", "echo")
    api.get_child_mode.return_value = True
    await state.async_start()
    await drain_refreshes(state)

    assert state.state("B") == {
        "kids": True,
        "child": "child-id",
        "last_child": "child-id",
    }
    assert state.state("A")["kids"] is False
    assert api.get_child_mode.await_args_list == [
        call(state.login, "A", "echo"),
        call(state.login, "B", "echo"),
    ]
    assert listener.call_count == 2
    for _ in range(3):
        state.track("B", "echo")
        await state.async_start()
        await drain_refreshes(state)
    assert api.get_child_profiles.await_count == 2
    assert api.get_child_mode.await_count == 2
    timer.assert_called_once_with(state.hass, state._async_interval, KIDS_SCAN_INTERVAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("before_snapshot", [False, True])
@pytest.mark.parametrize("polling_active", [False, True])
async def test_concurrent_starts_recheck_after_refresh_lock(
    kids, before_snapshot, polling_active
):
    """Queued starts initialize a missed device once, or skip one already read."""
    state, api, timer = kids
    if polling_active:
        state.track("cached", "echo")
        await state.async_start()
        await drain_refreshes(state)
        api.get_child_profiles.reset_mock()
        api.get_child_mode.reset_mock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block(*args):
        entered.set()
        await release.wait()
        return [] if before_snapshot else False

    if before_snapshot:
        api.get_child_profiles.side_effect = block
    else:
        api.get_child_mode.side_effect = block
    state.track("A", "echo")
    first = asyncio.create_task(state.async_start())
    await asyncio.wait_for(entered.wait(), 1)
    state.track("B", "echo")
    starts = [asyncio.create_task(state.async_start()) for _ in range(3)]
    # Starts return while their background refreshes wait for the held lock.
    await asyncio.sleep(0)
    assert all(task.done() for task in starts)
    assert api.get_child_profiles.await_count == 1
    release.set()
    await asyncio.wait_for(asyncio.gather(first, *starts), 1)
    await drain_refreshes(state)

    assert state.state("B")["kids"] is False
    assert api.get_child_mode.await_args_list == [
        call(state.login, "A", "echo"),
        call(state.login, "B", "echo"),
    ]
    # An active start snapshots unknown devices before fetching profiles;
    # a full refresh snapshots all devices after fetching profiles.
    assert api.get_child_profiles.await_count == (
        1 if before_snapshot and not polling_active else 2
    )
    assert timer.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, RuntimeError("API failed")])
async def test_unknown_reads_retry_and_failed_polls_preserve_cache(kids, failure):
    """Unreadable devices can retry on start; cached devices retain their values."""
    state, api, _ = kids
    state.track("A", "echo")
    api.get_child_profiles.return_value = [
        {"directedId": "child-id", "firstName": "Child"}
    ]
    api.get_child_mode.return_value = True
    await state.async_start()
    await drain_refreshes(state)
    cached = state.state("A").copy()
    state.track("B", "echo")
    api.get_child_profiles.side_effect = RuntimeError("Profiles failed")
    api.get_child_mode.side_effect = failure
    api.get_child_mode.return_value = None
    await state.async_start()
    await drain_refreshes(state)
    assert state.state("B")["kids"] is None
    assert state.state("A") == cached
    assert state.child_options == ["Child"]

    await state._async_interval(None)
    assert state.state("A") == cached
    assert state.state("B")["kids"] is None
    api.get_child_mode.side_effect = None
    api.get_child_mode.return_value = False
    await state.async_start()
    await drain_refreshes(state)
    assert state.state("B")["kids"] is False
    assert state.state("A") == cached
    await state.async_start()
    await drain_refreshes(state)
    assert api.get_child_mode.await_count == 5


@pytest.mark.asyncio
async def test_explicit_refresh_waits_and_refreshes_known_devices(kids):
    """Command and interval refreshes remain serialized and refresh all devices."""
    state, api, timer = kids
    entered = asyncio.Event()
    release = asyncio.Event()

    async def read_mode(*args):
        entered.set()
        await release.wait()
        return False

    state.track("A", "echo")
    api.get_child_mode.side_effect = read_mode
    first = asyncio.create_task(state.async_start())
    await asyncio.wait_for(entered.wait(), 1)
    explicit = asyncio.create_task(state.async_refresh())
    interval = asyncio.create_task(state._async_interval(None))
    await asyncio.sleep(0)
    assert api.get_child_profiles.await_count == 1
    release.set()
    await asyncio.wait_for(asyncio.gather(first, explicit, interval), 1)
    await drain_refreshes(state)
    assert api.get_child_mode.await_count == 3
    assert api.get_child_profiles.await_count == 3
    state.async_stop()
    timer.return_value.assert_called_once_with()
    await state.async_start()
    await drain_refreshes(state)
    assert timer.call_count == 2
    assert api.get_child_mode.await_count == 4


@pytest.mark.asyncio
async def test_failed_assignment_keeps_last_child(kids):
    """A later full refresh still preserves an unreadable child assignment."""
    state, api, _ = kids
    state.track("A", "echo")
    api.get_child_mode.return_value = True
    await state.async_start()
    await drain_refreshes(state)
    cached = state.state("A").copy()
    api.get_device_child.side_effect = RuntimeError("Assignment failed")
    await state.async_refresh()
    assert state.state("A") == cached


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [socket.gaierror("DNS lookup failed"), RuntimeError("API failed")]
)
async def test_start_returns_before_profile_failure_and_later_poll_recovers(
    kids, failure
):
    """A slow failing optional lookup cannot hold up platform initialization."""
    state, api, timer = kids
    state.track("A", "echo")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fail_profiles(*args):
        entered.set()
        await release.wait()
        raise failure

    api.get_child_profiles.side_effect = fail_profiles
    await asyncio.wait_for(state.async_start(), 1)
    await asyncio.wait_for(entered.wait(), 1)
    assert state.state("A")["kids"] is None
    api.get_child_mode.assert_not_awaited()
    timer.assert_called_once_with(state.hass, state._async_interval, KIDS_SCAN_INTERVAL)
    release.set()
    await drain_refreshes(state)
    assert state.state("A")["kids"] is False

    api.get_child_profiles.side_effect = None
    api.get_child_profiles.return_value = [
        {"directedId": "child-id", "firstName": "Child"}
    ]
    api.get_child_mode.return_value = True
    await state._async_interval(None)
    assert state.child_options == ["Child"]
    assert state.state("A")["child"] == "child-id"


@pytest.mark.asyncio
@pytest.mark.parametrize("during_interval", [False, True])
async def test_stop_cancels_running_and_queued_refreshes(kids, during_interval):
    """Unload cancels both the API request and refreshes waiting for its lock."""
    state, api, timer = kids
    state.track("A", "echo")
    await state.async_start()
    await drain_refreshes(state)
    cached = state.state("A").copy()
    entered = asyncio.Event()

    async def block(*args):
        entered.set()
        await asyncio.Event().wait()

    api.get_child_profiles.side_effect = block
    state.track("B", "echo")
    interval = None
    if during_interval:
        interval = asyncio.create_task(state._async_interval(None))
    else:
        await state.async_start()
    await asyncio.wait_for(entered.wait(), 1)
    await state.async_start()
    await asyncio.sleep(0)
    tasks = list(state._refresh_tasks)
    assert len(tasks) == 2
    api.get_child_mode.reset_mock()
    listener = MagicMock()
    state.async_add_listener(listener)
    state.async_stop()
    state.async_stop()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    if interval is not None:
        with pytest.raises(asyncio.CancelledError):
            await interval
    assert not state._refresh_tasks
    assert not state._refresh_lock.locked()
    timer.return_value.assert_called_once_with()
    api.get_child_mode.assert_not_awaited()
    listener.assert_not_called()
    assert state.state("A") == cached
    calls = api.get_child_profiles.await_count
    await state._async_interval(None)
    assert api.get_child_profiles.await_count == calls

    api.get_child_profiles.side_effect = None
    await state.async_start()
    await drain_refreshes(state)
    assert state.state("B")["kids"] is False
    assert timer.call_count == 2


@pytest.mark.asyncio
async def test_switch_setup_does_not_wait_for_profiles(kids, tmp_path):
    """Home Assistant startup and switch setup finish during a blocked lookup."""
    from homeassistant.core import HomeAssistant

    from custom_components.alexa_media.switch import async_setup_platform

    state, api, _ = kids
    hass = HomeAssistant(str(tmp_path))
    state.hass = hass
    entered = asyncio.Event()
    release = asyncio.Event()

    async def profiles(*args):
        entered.set()
        await release.wait()
        raise socket.gaierror("DNS lookup failed")

    api.get_child_profiles.side_effect = profiles
    client = MagicMock(device_serial_number="A")
    account = {
        "devices": {
            "media_player": {"A": {"deviceFamily": "ECHO", "deviceType": "echo"}}
        },
        "entities": {
            "media_player": {"A": client},
            "switch": {"A": {}},
            "amazon_kids_switch": [],
        },
        "login_obj": state.login,
        "amazon_kids": state,
    }
    install_account(hass, "test@example.com", account)
    add = MagicMock()
    try:
        assert (
            await asyncio.wait_for(
                async_setup_platform(hass, {"email": "test@example.com"}, add), 1
            )
            is True
        )
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(hass.async_block_till_done(), 1)
        add.assert_called_once()
        assert account["entities"]["amazon_kids_switch"][0].available is False
        release.set()
        await drain_refreshes(state)
        assert account["entities"]["amazon_kids_switch"][0].available is True
    finally:
        state.async_stop()
        await asyncio.gather(*state._refresh_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_entities_wait_for_parent_dashboard(kids):
    """Switch and select appear once a refresh finds the parent dashboard."""
    state, api, _ = kids
    api.supports_child_profiles.return_value = False
    added = []

    async def add_switches():
        added.append("switch")
        return True

    async def add_selects():
        added.append("select")
        return True

    state.track("A", "echo")
    await state.async_add_when_dashboard(add_switches)
    await state.async_add_when_dashboard(add_selects)
    await state.async_refresh()
    # No dashboard (amazon.nl, or DNS not ready yet): nothing is added, but
    # the binary sensor's child mode state is still read.
    assert added == []
    assert state.dashboard_available is False
    assert state.state("A")["kids"] is False

    api.supports_child_profiles.return_value = True
    await state.async_refresh()
    assert added == ["switch", "select"]
    assert state.dashboard_available is True

    # Found once: later polls neither look up nor add again, and a platform
    # set up after that adds its entities right away.
    await state.async_refresh()
    assert api.supports_child_profiles.await_count == 2

    async def add_late():
        added.append("late")
        return True

    assert await state.async_add_when_dashboard(add_late) is True
    assert added == ["switch", "select", "late"]


@pytest.mark.asyncio
async def test_failed_dashboard_check_or_add_does_not_stop_the_poll(kids):
    """A failing lookup or platform leaves the poll and other platforms working."""
    state, api, _ = kids
    api.supports_child_profiles.side_effect = OSError("resolver down")
    added = []
    broken = True

    async def add_broken():
        if broken:
            raise RuntimeError("platform failed")
        added.append("switch")
        return True

    async def add_selects():
        added.append("select")
        return True

    state.track("A", "echo")
    await state.async_add_when_dashboard(add_broken)
    await state.async_add_when_dashboard(add_selects)
    await state.async_refresh()
    assert state.dashboard_available is None
    assert added == []
    assert state.state("A")["kids"] is False

    api.supports_child_profiles.side_effect = None
    await state.async_refresh()
    assert added == ["select"]
    assert state.dashboard_available is True

    # The failed platform is retried on later polls until it is added, and
    # then neither platform is added again.
    await state.async_refresh()
    assert added == ["select"]
    broken = False
    await state.async_refresh()
    await state.async_refresh()
    assert added == ["select", "switch"]


@pytest.mark.asyncio
async def test_unsuccessful_add_is_retried(kids):
    """An add that reports failure is retried, including one made right away."""
    state, _, _ = kids
    results = [False, True]
    calls = []

    async def add_switches():
        calls.append("switch")
        return results.pop(0)

    await state.async_refresh()
    assert state.dashboard_available is True
    # The dashboard is known, so the add runs right away and reports failure.
    assert await state.async_add_when_dashboard(add_switches) is False
    assert calls == ["switch"]

    await state.async_refresh()
    await state.async_refresh()
    assert calls == ["switch", "switch"]


@pytest.mark.asyncio
async def test_stop_drops_entities_waiting_for_dashboard(kids):
    """Entities still waiting are not added after the account is unloaded."""
    state, api, _ = kids
    api.supports_child_profiles.return_value = False
    added = []

    async def add_switches():
        added.append("switch")
        return True

    await state.async_add_when_dashboard(add_switches)
    await state.async_refresh()
    state.async_stop()
    api.supports_child_profiles.return_value = True
    await state.async_refresh()
    assert added == []


@pytest.mark.asyncio
async def test_select_setup_skips_marketplace_without_dashboard(kids, tmp_path):
    """Without a parent dashboard the select platform adds no entities."""
    from homeassistant.core import HomeAssistant

    from custom_components.alexa_media.select import async_setup_platform

    state, api, _ = kids
    api.supports_child_profiles.return_value = False
    hass = HomeAssistant(str(tmp_path))
    state.hass = hass
    account = {
        "devices": {
            "media_player": {"A": {"deviceFamily": "ECHO", "deviceType": "echo"}}
        },
        "entities": {
            "media_player": {"A": MagicMock(device_serial_number="A")},
            "select": [],
        },
        "login_obj": state.login,
        "amazon_kids": state,
    }
    install_account(hass, "test@example.com", account)
    try:
        with patch(
            "custom_components.alexa_media.select.add_devices",
            new_callable=AsyncMock,
            return_value=True,
        ) as add:
            assert (
                await async_setup_platform(
                    hass, {"email": "test@example.com"}, MagicMock()
                )
                is True
            )
            await drain_refreshes(state)
            add.assert_not_awaited()
            assert account["entities"]["select"] == []
            assert state.state("A")["kids"] is False
    finally:
        state.async_stop()
        await asyncio.gather(*state._refresh_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_select_setup_reports_and_retries_failed_add(kids, tmp_path):
    """A failed add fails setup, is retried and lists each select only once."""
    from homeassistant.core import HomeAssistant

    from custom_components.alexa_media.select import async_setup_platform

    state, _, _ = kids
    hass = HomeAssistant(str(tmp_path))
    state.hass = hass
    account = {
        "devices": {
            "media_player": {"A": {"deviceFamily": "ECHO", "deviceType": "echo"}}
        },
        "entities": {
            "media_player": {"A": MagicMock(device_serial_number="A")},
            "select": [],
        },
        "login_obj": state.login,
        "amazon_kids": state,
    }
    install_account(hass, "test@example.com", account)
    await state.async_refresh()
    assert state.dashboard_available is True
    try:
        with patch(
            "custom_components.alexa_media.select.add_devices",
            new_callable=AsyncMock,
            side_effect=[False, True],
        ) as add:
            assert (
                await async_setup_platform(
                    hass, {"email": "test@example.com"}, MagicMock()
                )
                is False
            )
            await drain_refreshes(state)
            await state.async_refresh()
            assert add.await_count == 2
            assert len(account["entities"]["select"]) == 1
    finally:
        state.async_stop()
        await asyncio.gather(*state._refresh_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_alexapy_without_dashboard_check_keeps_entities(kids):
    """An alexapy that cannot check the dashboard still gets the entities."""
    state, api, _ = kids
    del api.supports_child_profiles
    added = []

    async def add_switches():
        added.append("switch")
        return True

    await state.async_add_when_dashboard(add_switches)
    await state.async_refresh()
    assert added == ["switch"]
    assert state.dashboard_available is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing", ["get_child_profiles", "get_child_mode", "get_device_child"]
)
async def test_login_error_stops_the_poll_and_asks_for_a_login_once(kids, failing):
    """A lost login is reported once, keeps the cache and recovers afterwards."""
    state, api, _ = kids
    state.login.status = {"login_successful": True}
    state.track("A", "echo")
    state.track("B", "echo")
    api.get_child_profiles.return_value = [
        {"directedId": "child-id", "firstName": "Child"}
    ]
    api.get_child_mode.return_value = True
    await state.async_refresh()
    cached = {serial: state.state(serial).copy() for serial in ("A", "B")}
    listener = MagicMock()
    state.async_add_listener(listener)

    def _signed_out(*_args):
        state.login.status = {"login_successful": False}
        raise AlexapyLoginError("sign-in page")

    api.reset_mock()
    getattr(api, failing).side_effect = _signed_out
    with patch(
        "custom_components.alexa_media.amazon_kids.async_recover_login",
        AsyncMock(return_value=False),
    ) as report:
        await state.async_refresh()
        report.assert_awaited_once_with(state.hass, state.login)
        # Nothing else is read once the login is known to be lost.
        assert getattr(api, failing).await_count == 1
        assert api.get_child_mode.await_count <= 1

        # Polls wait for the new login instead of asking for it again.
        reads = len(api.mock_calls)
        await state.async_refresh()
        assert len(api.mock_calls) == reads
        report.assert_awaited_once()
        assert {serial: state.state(serial) for serial in ("A", "B")} == cached
        assert state.child_options == ["Child"]

        getattr(api, failing).side_effect = None
        api.get_child_mode.return_value = False
        state.login.status = {"login_successful": True}
        await state.async_refresh()
        report.assert_awaited_once()
    assert state.state("A")["kids"] is False
    assert state.state("B")["kids"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["get_child_profiles", "get_device_child"])
async def test_dashboard_refusing_a_working_login_keeps_devices_updating(kids, refused):
    """A sign-in page from the parent dashboard alone does not stop the poll."""
    state, api, _ = kids
    for serial in ("A", "B", "C"):
        state.track(serial, "echo")
    api.get_child_profiles.return_value = [
        {"directedId": "child-id", "firstName": "Child"}
    ]
    api.get_child_mode.return_value = True
    await state.async_refresh()

    api.reset_mock()
    getattr(api, refused).side_effect = AlexapyLoginError("sign-in page")
    api.get_child_mode.side_effect = lambda _login, serial, _type: serial != "C"
    with patch(
        "custom_components.alexa_media.amazon_kids.async_recover_login",
        AsyncMock(return_value=True),
    ) as recover:
        await state.async_refresh()
    # The dashboard is asked, and the login tested, only once per poll.
    recover.assert_awaited_once_with(state.hass, state.login)
    assert api.get_device_child.await_count == int(refused == "get_device_child")
    assert [state.state(serial)["kids"] for serial in "ABC"] == [True, True, False]
    assert state.state("A")["child"] == state.state("B")["child"] == "child-id"
    assert state.child_options == ["Child"]


@pytest.mark.asyncio
async def test_device_refusing_a_working_login_does_not_block_the_others(kids):
    """Devices after one that keeps answering with a sign-in page are read."""
    state, api, _ = kids
    for serial in ("A", "B", "C"):
        state.track(serial, "echo")
    await state.async_refresh()

    async def _mode(_login, serial, _type):
        if serial == "A":
            raise AlexapyLoginError("sign-in page")
        return True

    api.get_child_mode.side_effect = _mode
    with patch(
        "custom_components.alexa_media.amazon_kids.async_recover_login",
        AsyncMock(return_value=True),
    ) as recover:
        await state.async_refresh()
    recover.assert_awaited_once_with(state.hass, state.login)
    assert [state.state(serial)["kids"] for serial in "ABC"] == [False, True, True]


def test_amazon_kids_untrack_forgets_removed_echo(kids):
    """Untracking drops polling and cached state for a removed device."""
    state, _api, _ = kids
    state.track("A", "echo")
    state.devices["A"] = {"kids": True, "child": "kid", "last_child": "kid"}
    state.track("B", "echo")

    state.untrack("A")

    assert "A" not in state._tracked
    assert "A" not in state.devices
    assert "B" in state._tracked
    assert state.state("A") == {"kids": None, "child": None, "last_child": None}
    state.untrack("missing")


@pytest.mark.asyncio
async def test_untrack_rejects_inflight_read_even_after_retrack(kids):
    """A read started before retirement cannot repopulate the retired serial."""
    state, api, _timer = kids
    state.track("A", "echo")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_mode(_login, serial, _device_type):
        assert serial == "A"
        entered.set()
        await release.wait()
        return True

    api.get_child_mode.side_effect = slow_mode
    read = asyncio.create_task(state._async_read())
    await asyncio.wait_for(entered.wait(), timeout=1)
    state.untrack("A")
    state.track("A", "echo")
    release.set()
    await read
    assert state.state("A") == {"kids": None, "child": None, "last_child": None}


@pytest.mark.asyncio
async def test_untrack_other_serial_during_inflight_read_skips_it(kids):
    """Retiring serial B while serial A is awaited cannot repopulate B."""
    state, api, _timer = kids
    state.track("A", "echo")
    state.track("B", "echo")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_mode(_login, serial, _device_type):
        if serial == "A":
            entered.set()
            await release.wait()
        return True

    api.get_child_mode.side_effect = slow_mode
    read = asyncio.create_task(state._async_read())
    await asyncio.wait_for(entered.wait(), timeout=1)
    state.untrack("B")
    release.set()
    await read
    assert state.state("A")["kids"] is True
    assert "B" not in state.devices
