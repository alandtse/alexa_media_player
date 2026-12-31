"""Regression tests for expiry events from independently verified mobile timers."""

from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import alexa_media as amp
from custom_components.alexa_media import mobile_app as mobile, sensor
from custom_components.alexa_media.mobile_app import MOBILE_TIMER_SOURCE


@pytest.fixture
def timer_sensor(monkeypatch):
    clock = SimpleNamespace(now=datetime(2026, 12, 23, tzinfo=timezone.utc))
    callbacks = []

    def track(_hass, action, when):
        cancel = Mock()
        callbacks.append((action, when, cancel))
        return cancel

    monkeypatch.setattr(sensor.dt, "now", lambda: clock.now)
    monkeypatch.setattr(sensor.dt, "utcnow", lambda: clock.now)
    monkeypatch.setattr(sensor, "async_track_point_in_utc_time", track)
    clock.account = {"mobile_timer_runs": {}}
    monkeypatch.setattr(sensor, "get_account", lambda *_: clock.account)
    client = SimpleNamespace(
        unique_id="phone", device_serial_number="phone", assumed_state=False
    )
    entity = sensor.TimerSensor(client, {}, "test", mobile_timer=True)
    entity.hass = Mock()
    entity._trigger_event = Mock()
    return entity, clock, callbacks


def row(timer_id, deadline, status="ON"):
    return {
        "id": timer_id,
        "status": status,
        "triggerTime": deadline.isoformat(),
        "remainingTime": 60000,
        "version": None,
        MOBILE_TIMER_SOURCE: True,
    }


def publish(entity, clock, *rows):
    runs = clock.account["mobile_timer_runs"]
    # Simulate authoritative verification before publishing timer rows.
    active = {
        ("phone", item["id"]): datetime.fromisoformat(item["triggerTime"])
        for item in rows
    }
    for key, run in list(runs.items()):
        if active.get(key) != run.deadline:
            if run.deadline > clock.now:
                run.cancelled = True
            runs.pop(key)
    for key, deadline in active.items():
        if key not in runs:
            runs[key] = mobile.MobileTimerRun(deadline)
    clock.account["mobile_timer_rows"] = {("phone", item["id"]): item for item in rows}
    entity._n_dict = {item["id"]: item for item in rows}
    entity._process_raw_notifications()


def test_simultaneous_expiry_survives_refresh(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    first, second = row("first", deadline), row("second", deadline)
    publish(entity, clock, first, second)
    assert len(callbacks) == 2
    assert all(when == deadline for _, when, _ in callbacks)
    publish(entity, clock, first, second)
    assert len(callbacks) == 2
    clock.now = deadline
    callbacks[0][0](deadline)
    # A refresh initiated by the first event drops both expired rows.
    publish(entity, clock)
    assert entity._attr_native_value is None
    callbacks[1][2].assert_not_called()
    callbacks[1][0](deadline)
    # Simulate duplicated callback delivery.
    callbacks[0][0](deadline)
    callbacks[1][0](deadline)
    assert entity._trigger_event.call_count == 2
    assert {call.args[1][1]["id"] for call in entity._trigger_event.call_args_list} == {
        "first",
        "second",
    }


def test_mobile_deadline_remains_authoritative_at_zero_rounded_ms(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(microseconds=500)
    pending = row("short", deadline)
    pending["remainingTime"] = 0
    publish(entity, clock, pending)
    assert entity._next is pending
    assert entity._attr_native_value == deadline
    assert entity._timer_at_zero("short") is None
    assert len(callbacks) == 1
    assert callbacks[0][1] == deadline
    clock.now = deadline
    callbacks[0][0](deadline)
    entity._trigger_event.assert_called_once()


def test_cancellation_and_reschedule(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    publish(entity, clock, row("cancelled", deadline), row("changed", deadline))
    later = deadline + timedelta(minutes=1)
    publish(entity, clock, row("changed", later))
    assert len(callbacks) == 3
    callbacks[0][2].assert_called_once()
    callbacks[1][2].assert_called_once()
    clock.now = deadline
    callbacks[0][0](deadline)
    callbacks[1][0](deadline)
    entity._trigger_event.assert_not_called()
    clock.now = later
    callbacks[2][0](later)
    entity._trigger_event.assert_called_once()


@pytest.mark.asyncio
async def test_unload_cancels_pending_callbacks(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    publish(entity, clock, row("first", deadline), row("second", deadline))
    entity._listener = Mock()
    await entity.async_will_remove_from_hass()
    entity._listener.assert_called_once()
    for action, when, cancel in callbacks:
        cancel.assert_called_once()
        action(when)
    entity._trigger_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [404, "CANCELLED", "OFF", "rescheduled"])
async def test_verified_change_precedes_storage_and_sensor_refresh(
    timer_sensor, monkeypatch, terminal_status
):
    entity, clock, callbacks = timer_sensor
    state = clock.account
    timer_id = "12345678-1234-1234-1234-123456789abc_TIMER"
    key = ("phone", timer_id)
    deadline = clock.now + timedelta(minutes=1)
    later = deadline + timedelta(minutes=1)
    state["devices"] = {
        "media_player": {
            "phone": {mobile.MOBILE_APP: True, "deviceType": mobile.ANDROID_TYPE}
        }
    }
    state["mobile_timer_hints"] = {key: (time.monotonic(), "CREATE")}
    state["mobile_timer_store"] = SimpleNamespace(async_save=AsyncMock())
    first = {"id": timer_id, "status": "ON", "triggerTime": deadline.isoformat()}
    if terminal_status == 404:
        second = (404, None)
    elif terminal_status == "rescheduled":
        second = (200, {**first, "triggerTime": later.isoformat()})
    else:
        second = (200, {"id": timer_id, "status": terminal_status})
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(
        amp.AlexaAPI,
        "get_timer",
        AsyncMock(side_effect=[(200, first), second]),
        raising=False,
    )

    monkeypatch.setattr(
        amp,
        "async_dispatcher_send",
        lambda _hass, _signal, event: entity._handle_event(event),
    )

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            entity.hass,
            state,
            SimpleNamespace(email="test@example.com"),
            [],
            lambda: state,
        )

    rows = await refresh()
    publish(entity, clock, *rows)
    old_run = state["mobile_timer_runs"][key]
    assert len(callbacks) == 1
    clock.now = deadline - timedelta(seconds=1)
    state["mobile_timer_hints"][key] = (time.monotonic(), "UPDATE")

    async def delayed_save(_data):
        # Notification state is still the old snapshot while the write awaits.
        assert old_run.cancelled
        entity._process_raw_notifications()
        assert len(callbacks) == (2 if terminal_status == "rescheduled" else 1)
        clock.now = deadline
        callbacks[0][0](deadline)
        entity._trigger_event.assert_not_called()

    state["mobile_timer_store"].async_save.side_effect = delayed_save
    rows = await refresh()
    publish(entity, clock, *rows)
    if terminal_status == "rescheduled":
        assert len(callbacks) == 2
        clock.now = later
        callbacks[1][0](later)
        entity._trigger_event.assert_called_once()
    else:
        assert rows == []
        entity._trigger_event.assert_not_called()


@pytest.mark.asyncio
async def test_confirmed_timer_stays_available_during_failed_update(
    timer_sensor, monkeypatch
):
    entity, clock, _ = timer_sensor
    state = clock.account
    start = clock.now
    monkeypatch.setattr(
        amp,
        "time",
        SimpleNamespace(monotonic=lambda: (clock.now - start).total_seconds() + 100),
    )
    timer_id = "12345678-1234-1234-1234-123456789abc_TIMER"
    key = ("phone", timer_id)
    state["devices"] = {"media_player": {"phone": {mobile.MOBILE_APP: True}}}
    state["mobile_timer_hints"] = {key: (amp.time.monotonic(), "CREATE")}
    deadline = clock.now + timedelta(minutes=2)
    timer = AsyncMock(
        side_effect=[
            (
                200,
                {"id": timer_id, "status": "ON", "triggerTime": deadline.isoformat()},
            ),
            RuntimeError("failed update"),
            (404, None),
        ]
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(amp, "async_call_later", Mock(return_value=Mock()))

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: True
        )

    assert not entity.available
    publish(entity, clock, *(await refresh()))
    assert entity.available
    state["mobile_timer_hints"][key] = (amp.time.monotonic(), "UPDATE")
    publish(entity, clock, *(await refresh()))
    assert entity.available
    assert entity.native_value == deadline
    assert key in state["mobile_timer_hints"]
    clock.now += timedelta(seconds=64)
    publish(entity, clock, *(await refresh()))
    assert entity.available
    assert entity.native_value == deadline
    assert timer.await_count == 2
    clock.now += timedelta(seconds=1)
    publish(entity, clock, *(await refresh()))
    assert entity.available
    assert entity.native_value is None
    assert timer.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", ["storage", "lookup"])
async def test_verified_timer_expiry_survives_deferred_io(
    timer_sensor, monkeypatch, delay
):
    entity, clock, callbacks = timer_sensor
    state = clock.account
    timer_id = "12345678-1234-1234-1234-123456789abc_TIMER"
    other_id = "87654321-1234-1234-1234-123456789abc_TIMER"
    key = ("phone", timer_id)
    deadline = clock.now + timedelta(seconds=1)
    state["devices"] = {"media_player": {"phone": {mobile.MOBILE_APP: True}}}
    state["mobile_timer_hints"] = {
        ("phone", other_id): (time.monotonic(), "CREATE"),
        key: (time.monotonic(), "CREATE"),
    }

    def during_io():
        assert len(callbacks) == 1
        # An unrelated refresh of the old snapshot must not cancel the tracker.
        entity._process_raw_notifications()
        callbacks[0][2].assert_not_called()
        clock.now = deadline
        callbacks[0][0](deadline)
        entity._trigger_event.assert_called_once()

    async def lookup(_login, requested):
        if requested == timer_id:
            return 200, {
                "id": requested,
                "status": "ON",
                "triggerTime": deadline.isoformat(),
            }
        if delay == "lookup":
            during_io()
        return 404, None

    async def save(_data):
        if delay == "storage":
            during_io()

    state["mobile_timer_store"] = SimpleNamespace(async_save=save)
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", lookup, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(amp, "async_call_later", Mock(return_value=Mock()))
    monkeypatch.setattr(
        amp,
        "async_dispatcher_send",
        lambda _hass, _signal, event: entity._handle_event(event),
    )
    rows = await amp.async_merge_mobile_notifications(
        entity.hass, state, SimpleNamespace(email="test@example.com"), [], lambda: state
    )
    assert rows == []
    publish(entity, clock, *rows)
    callbacks[0][0](deadline)
    entity._trigger_event.assert_called_once()
    assert entity._trigger_event.call_args.args[1][1]["id"] == timer_id


def test_confirmed_run_before_listener_registration(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(seconds=1)
    item = row("confirmed", deadline)
    key = ("phone", item["id"])
    clock.account["mobile_timer_rows"] = {key: item}
    clock.account["mobile_timer_runs"][key] = mobile.MobileTimerRun(deadline)

    # The account confirmed the run before sensor registration/publication.
    assert not entity._active
    entity._sync_mobile_timer_events()
    entity._sync_mobile_timer_events()
    assert len(callbacks) == 1
    clock.now = deadline
    callbacks[0][0](deadline)
    entity._trigger_event.assert_called_once()
    assert entity._trigger_event.call_args.args[1][1]["id"] == item["id"]


def test_fired_guard_lives_as_long_as_confirmed_run(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(seconds=1)
    rows = [row(f"timer-{index}", deadline) for index in range(51)]
    clock.account["mobile_timer_rows"] = {("phone", item["id"]): item for item in rows}
    clock.account["mobile_timer_runs"] = {
        ("phone", item["id"]): mobile.MobileTimerRun(deadline) for item in rows
    }
    entity._sync_mobile_timer_events()
    assert len(callbacks) == len(rows)
    clock.now = deadline
    for action, when, _cancel in list(callbacks):
        action(when)
    assert entity._trigger_event.call_count == len(rows)

    # Reconciliation can run before the account prunes its expired rows.
    entity._sync_mobile_timer_events()
    assert len(callbacks) == len(rows)
    assert all(run.fired for run in clock.account["mobile_timer_runs"].values())
    for action, when, _cancel in callbacks:
        action(when)
    assert entity._trigger_event.call_count == len(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "next_read", ["none", "missing", "restart", "cancelled", "disabled", "in-flight"]
)
async def test_expired_confirmation_survives_refresh_before_registration(
    timer_sensor, monkeypatch, next_read
):
    entity, clock, callbacks = timer_sensor
    state = clock.account
    timer_id = "12345678-1234-1234-1234-123456789abc_TIMER"
    key = ("phone", timer_id)
    deadline = clock.now + timedelta(seconds=1)
    later = deadline + timedelta(minutes=1)
    state["devices"] = {"media_player": {"phone": {mobile.MOBILE_APP: True}}}
    state["mobile_timer_hints"] = {key: (time.monotonic(), "CREATE")}
    payload = {"id": timer_id, "status": "ON", "triggerTime": deadline.isoformat()}
    lookup = AsyncMock(return_value=(200, payload))
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", lookup, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(amp, "async_call_later", Mock(return_value=Mock()))

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: state
        )

    assert [item["id"] for item in await refresh()] == [timer_id]
    run = state["mobile_timer_runs"][key]
    assert not callbacks
    if next_read == "cancelled":
        clock.now = deadline - timedelta(microseconds=1)
        state["mobile_timer_hints"][key] = (time.monotonic(), "DELETE")
        lookup.return_value = (404, None)
        assert await refresh() == []
        assert run.cancelled

    if next_read == "disabled":
        state["entities"] = {
            "sensor": {"phone": {"Timer": SimpleNamespace(enabled=False)}}
        }
    if next_read == "in-flight":
        clock.now = deadline - timedelta(microseconds=1)
        state["mobile_timer_hints"][key] = (time.monotonic(), "UPDATE")

        async def delayed_lookup(_login, _timer_id):
            clock.now = deadline
            return 200, {**payload, "triggerTime": later.isoformat()}

        lookup.side_effect = delayed_lookup
    else:
        clock.now = deadline
    if next_read in ("missing", "restart"):
        state["mobile_timer_hints"][key] = (time.monotonic(), "UPDATE")
        lookup.return_value = (
            (404, None)
            if next_read == "missing"
            else (200, {**payload, "triggerTime": later.isoformat()})
        )

    rows = await refresh()
    if next_read in ("restart", "in-flight"):
        assert [item["triggerTime"] for item in rows] == [later.isoformat()]
    else:
        assert rows == []
    assert key not in state["mobile_timer_known"] or next_read in (
        "restart",
        "in-flight",
    )
    assert not callbacks

    # The sensor registers only after expiry and the cleanup refresh.
    entity._sync_mobile_timer_events()
    entity._sync_mobile_timer_events()
    if next_read in ("cancelled", "disabled"):
        assert not state["mobile_timer_due"]
        assert not callbacks
        return
    assert len(callbacks) == (2 if next_read in ("restart", "in-flight") else 1)
    assert callbacks[0][1] == deadline
    callbacks[0][0](deadline)
    callbacks[0][0](deadline)
    assert run.fired
    entity._trigger_event.assert_called_once()
    assert entity._trigger_event.call_args.args[1][1]["remainingTime"] == 0
    await refresh()
    assert not state["mobile_timer_due"]
    entity._sync_mobile_timer_events()
    assert len(callbacks) == (2 if next_read in ("restart", "in-flight") else 1)
