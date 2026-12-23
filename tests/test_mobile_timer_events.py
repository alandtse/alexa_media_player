"""Regression tests for expiry events from independently verified mobile timers."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.alexa_media import sensor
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
    client = SimpleNamespace(unique_id="phone", assumed_state=False)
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


def publish(entity, *rows):
    entity._n_dict = {item["id"]: item for item in rows}
    entity._process_raw_notifications()


def test_simultaneous_expiry_survives_refresh(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    first, second = row("first", deadline), row("second", deadline)
    publish(entity, first, second)
    assert len(callbacks) == 2
    assert all(when == deadline for _, when, _ in callbacks)
    publish(entity, first, second)
    assert len(callbacks) == 2
    clock.now = deadline
    callbacks[0][0](deadline)
    # A refresh initiated by the first event drops both expired rows.
    publish(entity)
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


def test_cancellation_and_reschedule(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    publish(entity, row("cancelled", deadline), row("changed", deadline))
    later = deadline + timedelta(minutes=1)
    publish(entity, row("changed", later))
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


def test_unload_cancels_pending_callbacks(timer_sensor):
    entity, clock, callbacks = timer_sensor
    deadline = clock.now + timedelta(minutes=1)
    publish(entity, row("first", deadline), row("second", deadline))
    entity._cancel_mobile_timer_events()
    for action, when, cancel in callbacks:
        cancel.assert_called_once()
        action(when)
    entity._trigger_event.assert_not_called()
