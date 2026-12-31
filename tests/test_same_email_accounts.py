"""Two entries sharing one email on different Amazon sites stay separate."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_URL
import pytest
from runtime_test_helpers import install_account, remove_account
from test_runtime_data import _entry, auto_enable_custom_integrations, fake_login

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media import (
    alarm_control_panel,
    binary_sensor,
    button,
    select,
    sensor,
    switch,
)
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.helpers import get_account, hide_email
from custom_components.alexa_media.notify import AlexaNotificationService

__all__ = ["auto_enable_custom_integrations", "fake_login"]

EMAIL = "test@example.com"
SITES = ("amazon.com", "amazon.co.uk")


class _Looked(Exception):
    """Stop a platform setup once it has resolved its account."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform", [alarm_control_panel, binary_sensor, button, select, sensor, switch]
)
@pytest.mark.parametrize("site", SITES)
async def test_discovery_resolves_the_account_for_its_site(
    platform, site, monkeypatch
) -> None:
    """Discovery passes the site in its payload, not in the platform config."""
    hass = MagicMock()
    accounts = {
        url: install_account(hass, EMAIL, {"login_obj": MagicMock(url=url)}, url=url)
        for url in SITES
    }
    found = []

    def _lookup(*args):
        found.append(get_account(*args))
        raise _Looked

    monkeypatch.setattr(platform, "get_account", _lookup)

    with pytest.raises(_Looked):
        await platform.async_setup_platform(
            hass,
            {},
            MagicMock(),
            {"config": {CONF_EMAIL: EMAIL, CONF_URL: site}},
        )

    assert found == [accounts[site]]


async def _setup_both(hass, fake_login):
    """Set up one entry per site for the same email."""
    entries = []
    for site in SITES:
        entry = _entry(EMAIL, site)
        entry.add_to_hass(hass)
        entries.append(entry)
    for entry in entries:
        if entry.state is not ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event", ["alexa_media_relogin_required", "alexa_media_relogin_success"]
)
async def test_relogin_events_only_reach_their_site(hass, fake_login, event) -> None:
    """A relogin event for one site leaves the other entry alone."""
    us, uk = await _setup_both(hass, fake_login)
    setup = alexa_media.setup_alexa
    setup.reset_mock()

    hass.bus.async_fire(event, {"email": hide_email(EMAIL), "url": "amazon.co.uk"})
    await hass.async_block_till_done()

    assert [call.args[1] for call in setup.await_args_list] == [uk]
    assert us.runtime_data["login_obj"].reset.await_count == 0


@pytest.mark.asyncio
async def test_removing_one_site_keeps_the_others_recovery(hass, fake_login) -> None:
    """Removal drops neither the sibling's listeners nor the shared cookie."""
    us, uk = await _setup_both(hass, fake_login)
    with patch.object(alexa_media, "AlexaLogin") as cleanup_login:
        assert await hass.config_entries.async_remove(us.entry_id)
        await hass.async_block_till_done()

    cleanup_login.assert_not_called()

    setup = alexa_media.setup_alexa
    setup.reset_mock()
    hass.bus.async_fire(
        "alexa_media_relogin_required",
        {"email": hide_email(EMAIL), "url": "amazon.co.uk"},
    )
    await hass.async_block_till_done()

    assert [call.args[1] for call in setup.await_args_list] == [uk]


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_device_fallback_does_not_cross_sites(shared, monkeypatch) -> None:
    """With a shared email, another entry's cached device list is discarded."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    for url in SITES if shared else SITES[:1]:
        install_account(hass, EMAIL, {}, url=url)
    cache = {EMAIL: ["sibling device"]}
    monkeypatch.setattr(alexa_media.AlexaAPI, "devices", cache)
    monkeypatch.setattr(
        alexa_media, "_fetch_devices_from_api", AsyncMock(return_value=(None, False))
    )

    result = await alexa_media._async_get_devices(hass, MagicMock(email=EMAIL))

    assert result == ([] if shared else ["sibling device"])


@pytest.mark.asyncio
async def test_announcement_stays_on_the_targeted_account() -> None:
    """The same serial on another site is not announced to."""
    service = object.__new__(AlexaNotificationService)
    service.hass = MagicMock()
    service.hass.states.get.return_value = None
    players = []
    for url, entity_id in zip(SITES, ("media_player.us", "media_player.uk")):
        player = MagicMock(
            entity_id=entity_id,
            device_serial_number="SERIAL",
            available=True,
            cluster_members=[],
        )
        player.async_send_announcement = AsyncMock()
        players.append(player)
        install_account(
            service.hass,
            EMAIL,
            {"entities": {"media_player": {"SERIAL": player}}, "options": {}},
            url=url,
        )

    await service.async_send_message(
        "hello", target=["media_player.us"], data={"type": "announce"}
    )

    players[0].async_send_announcement.assert_awaited_once()
    players[1].async_send_announcement.assert_not_awaited()


@pytest.mark.parametrize("site", SITES)
def test_dnd_update_only_reaches_its_site(site) -> None:
    """The same serial on another site keeps its own DND state."""
    switch_entity = object.__new__(switch.DNDSwitch)
    switch_entity._client = MagicMock(
        device_serial_number="SERIAL", dnd_state=False, **{"_login.url": SITES[0]}
    )
    switch_entity._switch_property = "dnd_state"
    switch_entity.schedule_update_ha_state = MagicMock()
    with (
        patch.object(switch.DNDSwitch, "enabled", True, create=True),
        patch.object(switch.DNDSwitch, "is_on", False, create=True),
    ):
        switch_entity._handle_event(
            {
                "dnd_update": [{"deviceSerialNumber": "SERIAL", "enabled": True}],
                "url": site,
            }
        )

    assert switch_entity._client.dnd_state is (site == SITES[0])


@pytest.mark.asyncio
async def test_deferred_dnd_refresh_stops_when_its_entry_unloads() -> None:
    """A pending refresh never uses the same-email sibling's login."""
    hass = MagicMock()
    us = install_account(
        hass, EMAIL, {"login_obj": MagicMock(url="amazon.com")}, url="amazon.com"
    )
    install_account(
        hass, EMAIL, {"login_obj": MagicMock(url="amazon.co.uk")}, url="amazon.co.uk"
    )
    lock = asyncio.Lock()
    pending = {EMAIL: True}
    last_run_times = {EMAIL: datetime.utcnow()}
    tasks: dict = {}
    refreshed = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def refresh(login):
        refreshed.append(login)

    async def fake_sleep(_delay):
        started.set()
        await release.wait()

    task = asyncio.create_task(
        alexa_media._run_deferred_dnd_update(
            hass,
            us,
            EMAIL,
            us["login_obj"],
            lock=lock,
            pending=pending,
            last_run_times=last_run_times,
            tasks=tasks,
            refresh=refresh,
            sleep=fake_sleep,
        )
    )
    await started.wait()

    remove_account(hass, EMAIL, "amazon.com")
    us.config_entry.runtime_data = None
    # Let the cooldown expire so the loop reaches the ownership check instead
    # of sleeping again.
    last_run_times[EMAIL] = None
    release.set()
    await task

    assert refreshed == []


@pytest.mark.asyncio
async def test_unload_cancels_a_deferred_dnd_refresh() -> None:
    """Unload cancels the deferred task instead of leaving it in its sleep."""
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": MagicMock()})
    entry = account.config_entry
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def wait_forever():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(wait_forever())
    account["deferred_dnd_tasks"] = {task}
    await started.wait()

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await alexa_media.async_unload_entry(hass, entry)

    assert cancelled.is_set()
    assert not account["deferred_dnd_tasks"]


@pytest.mark.asyncio
async def test_deferred_dnd_refresh_runs_for_the_originating_entry() -> None:
    """A live deferred refresh runs once with its own login and cleans up."""
    hass = MagicMock()
    account = install_account(
        hass, EMAIL, {"login_obj": MagicMock(url="amazon.com")}, url="amazon.com"
    )
    lock = asyncio.Lock()
    pending = {EMAIL: True}
    tasks: dict = {}
    refreshed = []

    async def refresh(login):
        refreshed.append(login)

    task = asyncio.create_task(
        alexa_media._run_deferred_dnd_update(
            hass,
            account,
            EMAIL,
            account["login_obj"],
            lock=lock,
            pending=pending,
            last_run_times={EMAIL: None},
            tasks=tasks,
            refresh=refresh,
        )
    )
    account["deferred_dnd_tasks"] = {task}
    await task

    assert refreshed == [account["login_obj"]]
    assert pending[EMAIL] is False
    assert EMAIL not in tasks
    assert not account["deferred_dnd_tasks"]


class _StopSetup(BaseException):
    """Abort setup_alexa once the DND hook has been installed."""


@pytest.mark.asyncio
async def test_throttled_dnd_refresh_is_tracked_and_cancelled_on_unload(hass) -> None:
    """The production wiring stores the deferred task and unload cancels it."""
    login = MagicMock(email=EMAIL, url="amazon.com", close_requested=False)
    login.session.closed = False
    login.status = {"login_successful": True}
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    account = install_account(
        hass, EMAIL, {"login_obj": login, "http2": None}, url="amazon.com"
    )
    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}
    entry.options = {}
    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    create_background = hass.async_create_background_task

    def _stop_last_called(target, name, *args, **kwargs):
        if name == f"{alexa_media.DOMAIN}_last_called_init":
            target.close()
            raise _StopSetup
        return create_background(target, name, *args, **kwargs)

    with (
        patch.object(alexa_media, "_register_account_device"),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(alexa_media, "get_metrics", return_value=None),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(alexa_media, "HTTP2EchoClient", side_effect=RuntimeError),
        patch.object(alexa_media, "AlexaMediaCoordinator", return_value=coordinator),
        patch.object(
            hass, "async_create_background_task", side_effect=_stop_last_called
        ),
        patch.object(
            alexa_media.AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        with pytest.raises(_StopSetup):
            await alexa_media.setup_alexa(hass, entry, login)

        hook = account["refresh_dnd_for_last_called"]
        payload = {"summary": "turn off do not disturb", "response": ""}
        await hook(login, payload)
        await hook(login, payload)
        deferred = account.get("deferred_dnd_tasks")
        assert deferred and all(not task.done() for task in deferred)
        deferred_snapshot = list(deferred)

        entry.runtime_data = account
        with (
            patch.object(alexa_media, "ALEXA_COMPONENTS", []),
            patch.object(alexa_media, "DEPENDENT_ALEXA_COMPONENTS", []),
            patch.object(alexa_media, "close_connections", AsyncMock()),
        ):
            assert isinstance(alexa_media.close_connections, AsyncMock)
            assert await alexa_media.async_unload_entry(hass, entry)

    assert not account["deferred_dnd_tasks"]
    assert deferred_snapshot
    assert all(task.cancelled() for task in deferred_snapshot)


@pytest.mark.asyncio
async def test_unload_cancels_every_deferred_dnd_refresh() -> None:
    """A newer refresh must not hide an older in-flight one from cleanup."""
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": MagicMock()})
    entry = account.config_entry
    tasks = []

    async def wait_forever():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    for _ in range(2):
        task = asyncio.create_task(wait_forever())
        tasks.append(task)
        account.setdefault("deferred_dnd_tasks", set()).add(task)
    await asyncio.sleep(0)

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await alexa_media.async_unload_entry(hass, entry)

    assert all(task.cancelled() for task in tasks)
    assert account["deferred_dnd_tasks"] == set()


@pytest.mark.asyncio
async def test_unload_cancels_overlapping_dnd_refreshes(hass) -> None:
    """A refresh blocked in its fetch and a newer one are both cancelled."""
    login = MagicMock(email=EMAIL, url="amazon.com", close_requested=False)
    login.session.closed = False
    login.status = {"login_successful": True}
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    account = install_account(
        hass, EMAIL, {"login_obj": login, "http2": None}, url="amazon.com"
    )
    entry = MagicMock()
    entry.data = {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}
    entry.options = {}
    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    create_background = hass.async_create_background_task

    def _stop_last_called(target, name, *args, **kwargs):
        if name == f"{alexa_media.DOMAIN}_last_called_init":
            target.close()
            raise _StopSetup
        return create_background(target, name, *args, **kwargs)

    started = asyncio.Event()
    release = asyncio.Event()
    block = {"on": False}

    async def _get_dnd(_login):
        if block["on"]:
            started.set()
            await release.wait()
        return {"doNotDisturbDeviceStatusList": []}

    try:
        with (
            patch.object(alexa_media, "_register_account_device"),
            patch.object(
                hass.config_entries, "async_forward_entry_setups", AsyncMock()
            ),
            patch.object(alexa_media, "get_metrics", return_value=None),
            patch.object(alexa_media, "publish_authentication"),
            patch.object(alexa_media, "HTTP2EchoClient", side_effect=RuntimeError),
            patch.object(
                alexa_media, "AlexaMediaCoordinator", return_value=coordinator
            ),
            patch.object(
                hass, "async_create_background_task", side_effect=_stop_last_called
            ),
            patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(seconds=1)),
            patch.object(alexa_media.AlexaAPI, "get_dnd_state", side_effect=_get_dnd),
        ):
            with pytest.raises(_StopSetup):
                await alexa_media.setup_alexa(hass, entry, login)

            hook = account["refresh_dnd_for_last_called"]
            payload = {"summary": "turn off do not disturb", "response": ""}
            # The first refresh sets the cooldown; the second is deferred.
            await hook(login, payload)
            await hook(login, payload)
            block["on"] = True
            await asyncio.wait_for(started.wait(), timeout=3)

            # A newer trigger while the first refresh is fetching.
            await hook(login, payload)
            deferred = account["deferred_dnd_tasks"]
            assert len(deferred) >= 2
            deferred_snapshot = list(deferred)

            entry.runtime_data = account
            with (
                patch.object(alexa_media, "ALEXA_COMPONENTS", []),
                patch.object(alexa_media, "DEPENDENT_ALEXA_COMPONENTS", []),
                patch.object(alexa_media, "close_connections", AsyncMock()),
            ):
                assert await alexa_media.async_unload_entry(hass, entry)

            assert account["deferred_dnd_tasks"] == set()
            assert all(task.cancelled() for task in deferred_snapshot)
    finally:
        release.set()


def _active_login(url):
    login = MagicMock(email=EMAIL, url=url, close_requested=False)
    login.session.closed = False
    login.status = {"login_successful": True}
    return login


@pytest.mark.asyncio
async def test_global_last_called_update_does_not_use_a_sibling() -> None:
    """A refresh of a removed entry is not stored on the other marketplace (#3824)."""
    hass = MagicMock()
    us_login = _active_login("amazon.com")
    install_account(hass, EMAIL, {"login_obj": us_login}, url="amazon.com")
    uk = install_account(
        hass, EMAIL, {"login_obj": _active_login("amazon.co.uk")}, url="amazon.co.uk"
    )
    remove_account(hass, EMAIL, "amazon.com")

    last_called = {"summary": "hello", "timestamp": 1, "serialNumber": "SERIAL"}
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=last_called),
        ),
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(hass, us_login, EMAIL)

    assert uk.get("last_called") is None
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_global_last_called_update_discards_a_replaced_runtime() -> None:
    """A runtime detached during the read does not receive the result (#3824)."""
    hass = MagicMock()
    us_login = _active_login("amazon.com")
    us = install_account(hass, EMAIL, {"login_obj": us_login}, url="amazon.com")
    last_called = {"summary": "hello", "timestamp": 1, "serialNumber": "SERIAL"}

    async def _read(_login):
        # The entry is unloaded or replaced while the history read is in flight.
        us.config_entry.runtime_data = None
        return last_called

    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(side_effect=_read),
        ),
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(hass, us_login, EMAIL)

    assert us.get("last_called") is None
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_retire_runtime_clears_email_device_cache() -> None:
    """Retiring failed entry runtime clears the email-keyed device fallback."""
    hass = MagicMock()
    login = MagicMock(close=AsyncMock())
    account = install_account(hass, EMAIL, {"login_obj": login}, url="amazon.com")
    entry = account.config_entry

    with patch.object(alexa_media.AlexaAPI, "devices", {EMAIL: ["stale"]}):
        await alexa_media._retire_runtime_account(hass, EMAIL, entry)

    assert entry.runtime_data is None
    assert EMAIL not in alexa_media.AlexaAPI.devices


@pytest.mark.asyncio
async def test_unload_clears_email_device_cache() -> None:
    """Unloading one of two same-email entries drops the shared cache."""
    hass = MagicMock()
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.co.uk")
    account = install_account(
        hass,
        EMAIL,
        {"login_obj": MagicMock()},
        url="amazon.com",
    )
    entry = account.config_entry

    with (
        patch.object(alexa_media.AlexaAPI, "devices", {EMAIL: ["stale sibling"]}),
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await alexa_media.async_unload_entry(hass, entry)
        assert EMAIL not in alexa_media.AlexaAPI.devices


@pytest.mark.asyncio
async def test_unload_waits_for_inflight_device_fetch_before_clearing_cache() -> None:
    """Cache teardown waits for the per-email fetch lock."""
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.com")
    entry = account.config_entry
    lock = asyncio.Lock()
    await lock.acquire()
    hass.data = {DATA_ALEXAMEDIA: {"device_fetch_locks": {EMAIL: lock}}}

    async def release_lock():
        await asyncio.sleep(0)
        lock.release()

    with (
        patch.object(alexa_media.AlexaAPI, "devices", {EMAIL: ["stale"]}),
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.close_connections", AsyncMock()),
    ):
        unload = asyncio.create_task(alexa_media.async_unload_entry(hass, entry))
        await asyncio.sleep(0)
        assert not unload.done()
        await release_lock()
        assert await unload
        assert EMAIL not in alexa_media.AlexaAPI.devices


@pytest.mark.asyncio
async def test_unload_without_runtime_still_clears_device_cache() -> None:
    """A failed setup with no runtime record still clears the email cache."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    entry = MagicMock(
        data={"email": EMAIL, "url": "amazon.com"},
        runtime_data=None,
    )
    with (
        patch.object(alexa_media.AlexaAPI, "devices", {EMAIL: ["stale"]}),
        patch.object(alexa_media, "get_account_or_none", return_value=None),
    ):
        assert await alexa_media.async_unload_entry(hass, entry)
    assert EMAIL not in alexa_media.AlexaAPI.devices
