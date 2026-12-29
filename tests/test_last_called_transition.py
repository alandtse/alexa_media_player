"""Regression tests for account-wide Last Called publication."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events
from runtime_test_helpers import install_account

from custom_components.alexa_media import async_unload_entry, last_called
from custom_components.alexa_media.activity import ActivityWorker
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.last_called import (
    publish_activity,
    refresh_last_called,
)
from custom_components.alexa_media.media_player import AlexaClient
from custom_components.alexa_media.notify import AlexaNotificationService

EMAIL = "test@example.com"
EVENT = "alexa_media_last_called_event"
TIMESTAMP = 1_770_000_000_000


@pytest.fixture
async def account(hass):
    """Install two players and the real legacy notify service."""
    login = SimpleNamespace(
        email=EMAIL,
        url="amazon.com",
        _headers={},
        _get_cookies_from_session=lambda: {"csrf": SimpleNamespace(value="test")},
        status={"login_successful": True},
        close_requested=False,
        session=SimpleNamespace(closed=False),
    )

    def make_player(serial, aliases=()):
        player = AlexaClient({}, login)
        player.hass = hass
        player.entity_id = f"media_player.{serial.lower()}"
        player._device_serial_number = serial
        player._device_name = serial
        player._app_device_list = [{"serialNumber": alias} for alias in aliases]
        player._available = True
        player._last_called_ready = True
        player.async_schedule_update_ha_state = Mock()

        def write_state():
            hass.states.async_set(
                player.entity_id,
                "idle" if player.available else STATE_UNAVAILABLE,
                player.extra_state_attributes,
            )

        player.async_write_ha_state = Mock(side_effect=write_state)
        return player

    previous = make_player("PREVIOUS")
    current = make_player("CURRENT", ("APP_CURRENT",))
    runtime = {
        "login_obj": login,
        "http2": True,
        "entities": {"media_player": {"PREVIOUS": previous, "CURRENT": current}},
    }
    notify = AlexaNotificationService(hass)
    hass.data[DATA_ALEXAMEDIA] = {"notify_service": notify}
    runtime = install_account(hass, EMAIL, runtime)
    await notify.async_setup(hass, "alexa_media", "alexa_media")
    return runtime, previous, current, notify


async def publish(hass, account, serial, timestamp, response=None):
    """Exercise the production update path with a supplied history result."""
    await refresh_last_called(
        hass,
        account["login_obj"],
        EMAIL,
        {
            "serialNumber": serial,
            "timestamp": timestamp,
            "summary": "lights on",
            "response": response,
        },
    )


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("http2", [False, True])
async def test_state_writes_precede_notify_registration_and_event(
    hass, account, monkeypatch, reverse_order, http2
):
    """Register and fire only after the old and new player states are written."""
    runtime, previous, current, notify = account
    runtime["http2"] = http2
    if reverse_order:
        runtime["entities"]["media_player"] = {"CURRENT": current, "PREVIOUS": previous}

    await publish(hass, runtime, "PREVIOUS", TIMESTAMP)
    assert notify.registered_targets["alexa_media_last_called"] == "PREVIOUS"
    await hass.async_block_till_done()

    effects = []
    register = notify.async_register_services

    async def check_registration():
        assert previous.extra_state_attributes["last_called"] is False
        assert current.extra_state_attributes["last_called"] is True
        assert hass.states.get(previous.entity_id).attributes["last_called"] is False
        assert hass.states.get(current.entity_id).attributes["last_called"] is True
        await register()
        effects.append("registered")

    refresh = AsyncMock(side_effect=check_registration)
    monkeypatch.setattr(notify, "async_register_services", refresh)

    @callback
    def record_event(event):
        assert notify.registered_targets["alexa_media_last_called"] == "CURRENT"
        effects.append(event.data)

    hass.bus.async_listen(EVENT, record_event)
    for player in (previous, current):
        player.async_schedule_update_ha_state.reset_mock()

    await publish(hass, runtime, "CURRENT", TIMESTAMP + 1)
    await hass.async_block_till_done()

    refresh.assert_awaited_once()
    assert effects == [
        "registered",
        {
            "last_called": "CURRENT",
            "name": "CURRENT",
            "entity_id": current.entity_id,
            "timestamp": TIMESTAMP + 1,
            "summary": "lights on",
            "response": None,
        },
    ]
    for player in (previous, current):
        if http2:
            player.async_schedule_update_ha_state.assert_not_called()
        else:
            player.async_schedule_update_ha_state.assert_called_once_with(
                force_refresh=True
            )


async def test_last_called_advances_only_for_newer_parents(hass, account):
    """Aliases, older records and revised response text leave the selection intact."""
    runtime, previous, current, _ = account
    events = async_capture_events(hass, EVENT)

    await publish(hass, runtime, "APP_CURRENT", TIMESTAMP, "original")
    await publish(hass, runtime, "CURRENT", TIMESTAMP, "corrected")
    await publish(hass, runtime, "PREVIOUS", TIMESTAMP)
    await publish(hass, runtime, "PREVIOUS", TIMESTAMP - 1)
    assert runtime["last_called"]["response"] == "original"
    assert hass.states.get(current.entity_id).attributes["last_called"] is True

    await publish(hass, runtime, "PREVIOUS", TIMESTAMP + 1)
    await hass.async_block_till_done()

    assert [event.data["last_called"] for event in events] == ["CURRENT", "PREVIOUS"]
    assert hass.states.get(current.entity_id).attributes["last_called"] is False
    assert hass.states.get(previous.entity_id).attributes["last_called"] is True
    assert runtime["last_called"]["timestamp"] == TIMESTAMP + 1


async def test_unload_suppresses_pending_dispatch(hass, account, monkeypatch):
    """Block an in-flight dispatch and a waiting transition once unload starts."""
    runtime, previous, _, notify = account
    entered = asyncio.Event()
    release = asyncio.Event()
    events = async_capture_events(hass, EVENT)

    async def register():
        entered.set()
        await release.wait()

    monkeypatch.setattr(notify, "async_register_services", register)
    first = asyncio.create_task(publish(hass, runtime, "PREVIOUS", TIMESTAMP))
    tasks = [first]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(publish(hass, runtime, "CURRENT", TIMESTAMP + 1))
        tasks.append(second)
        await asyncio.sleep(0)
        runtime["login_obj"].save_cookiefile = AsyncMock()
        runtime["login_obj"].close = AsyncMock()
        monkeypatch.setattr(
            hass.config_entries, "async_forward_entry_unload", AsyncMock()
        )
        entry = runtime.config_entry
        unloading = asyncio.create_task(async_unload_entry(hass, entry))
        tasks.append(unloading)
        await asyncio.sleep(0)
        assert runtime["last_called_unloading"]
        assert not unloading.done()
        release.set()
        await asyncio.gather(first, second)
        assert await unloading
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    await hass.async_block_till_done()

    assert runtime["last_called"]["serialNumber"] == "PREVIOUS"
    assert hass.states.get(previous.entity_id).attributes["last_called"] is True
    assert not events


async def test_transition_fires_without_legacy_notify(hass, account):
    """Emit the public event even while notify is unavailable."""
    runtime, _, current, _ = account
    hass.data[DATA_ALEXAMEDIA].pop("notify_service")
    events = async_capture_events(hass, EVENT)
    await publish(hass, runtime, "CURRENT", TIMESTAMP)
    await hass.async_block_till_done()

    assert [event.data["entity_id"] for event in events] == [current.entity_id]
    assert hass.states.get(current.entity_id).attributes["last_called"] is True


async def test_player_added_after_history_refresh(hass, account):
    """Hydrate the late player's state and notify target from the account cache."""
    runtime, previous, current, notify = account
    current._last_called_ready = False
    current.available = False
    await publish(hass, runtime, "PREVIOUS", TIMESTAMP)
    await publish(hass, runtime, "APP_CURRENT", TIMESTAMP + 1)
    await hass.async_block_till_done()
    assert "alexa_media_last_called" not in notify.registered_targets
    assert hass.states.get(previous.entity_id).attributes["last_called"] is False

    events = async_capture_events(hass, EVENT)
    current.refresh = AsyncMock()
    await current.async_added_to_hass()
    await hass.async_block_till_done()

    state = hass.states.get(current.entity_id)
    assert state.attributes["last_called"] is True
    assert state.state == STATE_UNAVAILABLE
    assert state.attributes["available"] is False
    assert notify.registered_targets["alexa_media_last_called"] == "CURRENT"
    assert not events
    await current.async_will_remove_from_hass()


async def test_unload_cancels_active_history_request(hass, account, monkeypatch):
    """An in-flight history read is cancelled before unloading players."""
    runtime, _, _, _ = account
    started = asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "custom_components.alexa_media.activity.ACTIVITY_INITIAL_INTERVAL", 0
    )
    monkeypatch.setattr(
        "custom_components.alexa_media.activity.AlexaAPI.get_customer_history_records",
        read,
    )
    publish_records = AsyncMock()
    worker = ActivityWorker(hass, runtime, runtime["login_obj"], publish_records)
    runtime["activity_worker"] = worker
    runtime["login_obj"].save_cookiefile = AsyncMock()
    runtime["login_obj"].close = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_unload", AsyncMock())
    worker.hint("echo", "test-profile", "test")
    await asyncio.wait_for(started.wait(), 2)

    assert await async_unload_entry(hass, runtime.config_entry)
    assert worker.task.cancelled()
    assert not runtime["last_called_api_lock"].locked()
    publish_records.assert_not_awaited()


async def test_alias_refresh_reconciles_cached_last_called(hass, account):
    """New aliases update state and notify routing without replaying the event."""
    runtime, _, current, notify = account
    await publish(hass, runtime, "LATE_ALIAS", TIMESTAMP)
    await hass.async_block_till_done()
    assert "alexa_media_last_called" not in notify.registered_targets
    events = async_capture_events(hass, EVENT)
    current.schedule_update_ha_state = Mock()
    await current.refresh(
        {
            "accountName": "CURRENT",
            "deviceFamily": "ECHO",
            "deviceType": "ECHO",
            "serialNumber": "CURRENT",
            "appDeviceList": [{"serialNumber": "LATE_ALIAS"}],
            "deviceOwnerCustomerId": "test",
            "softwareVersion": "1",
            "online": True,
            "capabilities": [],
            "clusterMembers": [],
            "parentClusters": [],
            "auth_info": {
                "authenticated": True,
                "canAccessPrimeMusicContent": False,
                "customerEmail": EMAIL,
                "customerId": "test",
                "customerName": "Test",
            },
        },
        skip_api=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(current.entity_id).attributes["last_called"] is True
    assert notify.registered_targets["alexa_media_last_called"] == "CURRENT"
    assert not events


async def test_last_active_writes_states_before_event_without_moving_notify(
    hass, account, caplog
):
    caplog.set_level("DEBUG", logger="custom_components.alexa_media.last_called")
    runtime, previous, current, notify = account
    events = []

    @callback
    def observe(event):
        assert hass.states.get(previous.entity_id).attributes["last_active"] is False
        assert hass.states.get(current.entity_id).attributes["last_active"] is True
        assert notify.registered_targets["alexa_media_last_called"] == "PREVIOUS"
        events.append(event.data)

    await publish_activity(
        hass,
        runtime,
        runtime["login_obj"],
        [
            {
                "deviceSerialNumber": "PREVIOUS",
                "creationTimestamp": TIMESTAMP,
                "description": {"summary": "good night"},
                "utteranceType": "GENERAL",
            }
        ],
        AsyncMock(),
    )
    await hass.async_block_till_done()
    hass.bus.async_listen("alexa_media_last_active_event", observe)
    await publish_activity(
        hass,
        runtime,
        runtime["login_obj"],
        [
            {
                "deviceSerialNumber": "APP_CURRENT",
                "creationTimestamp": TIMESTAMP + 1,
                "description": {"summary": ""},
                "utteranceType": "ROUTINES_3P",
            }
        ],
        AsyncMock(),
    )
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0]["entity_id"] == current.entity_id
    assert events[0]["utterance_type"] == "ROUTINES_3P"
    assert current.extra_state_attributes["last_active_timestamp"] == TIMESTAMP + 1
    assert previous.extra_state_attributes["last_called"] is True
    assert current.extra_state_attributes["last_called"] is False
    assert "Published alexa_media_last_called_event:" in caplog.text
    assert "Last Called unchanged: no eligible voice activity" in caplog.text
    assert "Published alexa_media_last_active_event:" in caplog.text
    assert "good night" not in caplog.text


async def test_failed_notify_registration_defers_only_last_called(
    hass, account, monkeypatch
):
    runtime, previous, current, notify = account
    called = async_capture_events(hass, EVENT)
    active = async_capture_events(hass, "alexa_media_last_active_event")
    register = notify.async_register_services
    attempt = AsyncMock(side_effect=RuntimeError("registration failed"))
    monkeypatch.setattr(notify, "async_register_services", attempt)
    records = [
        {
            "deviceSerialNumber": "PREVIOUS",
            "creationTimestamp": TIMESTAMP,
            "description": {"summary": "first command"},
            "utteranceType": "GENERAL",
        },
        {
            "deviceSerialNumber": "APP_CURRENT",
            "creationTimestamp": TIMESTAMP + 1,
            "description": {"summary": ""},
            "utteranceType": "ROUTINES_3P",
        },
    ]
    await publish_activity(hass, runtime, runtime["login_obj"], records, AsyncMock())
    await hass.async_block_till_done()
    attempt.assert_awaited_once()
    assert not called
    assert runtime["last_called_notify_pending"]
    assert runtime["last_called"]["timestamp"] == TIMESTAMP
    assert previous.extra_state_attributes["last_called"]
    assert runtime["last_active"]["timestamp"] == TIMESTAMP + 1
    assert current.extra_state_attributes["last_active"]
    assert len(active) == 1
    assert active[0].data["entity_id"] == current.entity_id

    retry_task = runtime["last_called_publication_task"]
    monkeypatch.setattr(notify, "async_register_services", register)
    await publish(hass, runtime, "CURRENT", TIMESTAMP - 1)
    assert not called
    # Retry an equal timestamp: never replace the accepted device or summary.
    await publish(hass, runtime, "CURRENT", TIMESTAMP, "revised")
    await hass.async_block_till_done()
    assert "last_called_notify_pending" not in runtime
    assert notify.registered_targets["alexa_media_last_called"] == "PREVIOUS"
    assert len(called) == 1
    assert called[0].data["summary"] == "first command"
    assert called[0].data["entity_id"] == previous.entity_id
    await publish(hass, runtime, "PREVIOUS", TIMESTAMP)
    await hass.async_block_till_done()
    assert len(called) == 1
    assert len(active) == 1
    await asyncio.wait_for(retry_task, 2)
    assert "last_called_publication_task" not in runtime


async def test_deferred_publication_recovers_without_activity_replay(
    hass, account, monkeypatch
):
    """Recover an accepted selection without replaying voice or activity events."""
    runtime, previous, _, notify = account
    called = async_capture_events(hass, EVENT)
    voice = async_capture_events(hass, "alexa_media_voice_command")
    active = async_capture_events(hass, "alexa_media_activity")
    register = notify.async_register_services
    attempt = AsyncMock(side_effect=[RuntimeError("temporary failure"), None])

    async def retry_registration():
        await attempt()
        await register()

    monkeypatch.setattr(notify, "async_register_services", retry_registration)
    monkeypatch.setattr(last_called, "_NOTIFY_RETRY_DELAYS", (0,))
    records = [
        {
            "deviceSerialNumber": "PREVIOUS",
            "creationTimestamp": TIMESTAMP,
            "description": {"summary": "first command"},
            "utteranceType": "GENERAL",
        }
    ]
    await publish_activity(hass, runtime, runtime["login_obj"], records, AsyncMock())
    task = runtime["last_called_publication_task"]
    assert runtime["last_called_notify_pending"]
    await asyncio.wait_for(task, 2)
    await publish_activity(hass, runtime, runtime["login_obj"], records, AsyncMock())
    await hass.async_block_till_done()
    assert attempt.await_count == 2
    assert "last_called_notify_pending" not in runtime
    assert "last_called_publication_task" not in runtime
    assert notify.registered_targets["alexa_media_last_called"] == "PREVIOUS"
    assert len(called) == len(voice) == len(active) == 1
    assert called[0].data["entity_id"] == previous.entity_id


async def test_deferred_publication_bounded_and_cancelled_on_unload(
    hass, account, monkeypatch
):
    """Exhaust a retry batch, restart from cache, then cancel on unload."""
    runtime, _, _, notify = account
    attempt = AsyncMock(side_effect=RuntimeError("registration failed"))
    monkeypatch.setattr(notify, "async_register_services", attempt)
    monkeypatch.setattr(last_called, "_NOTIFY_RETRY_DELAYS", (0, 0))
    await publish(hass, runtime, "CURRENT", TIMESTAMP)
    await asyncio.wait_for(runtime["last_called_publication_task"], 2)
    assert attempt.await_count == 3
    assert runtime["last_called_notify_pending"]
    assert "last_called_publication_task" not in runtime

    monkeypatch.setattr(last_called, "_NOTIFY_RETRY_DELAYS", (60,))
    last_called.schedule_last_called_publication_retry(
        hass, runtime, runtime["login_obj"]
    )
    task = runtime["last_called_publication_task"]
    last_called.schedule_last_called_publication_retry(
        hass, runtime, runtime["login_obj"]
    )
    assert runtime["last_called_publication_task"] is task
    runtime["login_obj"].save_cookiefile = AsyncMock()
    runtime["login_obj"].close = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_unload", AsyncMock())
    assert await async_unload_entry(hass, runtime.config_entry)
    assert task.cancelled()
    assert attempt.await_count == 3


async def test_cached_notify_failure_keeps_last_active_and_retries(
    hass, account, monkeypatch
):
    """Retry unchanged aliases from a non-winning player without replaying events."""
    runtime, previous, current, notify = account
    runtime["last_called"] = {
        "serialNumber": "APP_CURRENT",
        "timestamp": TIMESTAMP,
        "summary": "voice",
    }
    runtime["last_active"] = {
        "serialNumber": "APP_CURRENT",
        "timestamp": TIMESTAMP + 1,
        "summary": None,
        "response": None,
        "utterance_type": "ROUTINES_3P",
    }
    register = notify.async_register_services
    attempt = AsyncMock(side_effect=RuntimeError("registration failed"))
    monkeypatch.setattr(notify, "async_register_services", attempt)

    await previous._reconcile_last_called(runtime)
    attempt.assert_awaited_once()
    assert current.extra_state_attributes["last_active"] is True
    assert current.extra_state_attributes["last_called"] is True
    assert runtime["last_called_notify_refresh_pending"]

    monkeypatch.setattr(notify, "async_register_services", register)
    previous._capabilities = []
    previous.schedule_update_ha_state = Mock()
    # An ordinary refresh, with no changed alias, must retry registration.
    await previous.refresh(skip_api=True)
    assert "last_called_notify_refresh_pending" not in runtime
    assert notify.registered_targets["alexa_media_last_called"] == "CURRENT"
