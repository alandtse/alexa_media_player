"""Tests for sensor module.

Tests the sensor functionality using pytest-homeassistant-custom-component.
"""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.core import is_callback
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.sensor import (
    AlarmSensor,
    AlexaMediaNotificationSensor,
    TemperatureSensor,
    TimerSensor,
)


def test_notification_sensor_uses_its_client_marketplace_for_polling():
    """A shared email must resolve HTTP/2 through this sensor's client."""
    hass = MagicMock()
    install_account(hass, "same@example.com", {"http2": None}, url="amazon.com")
    install_account(
        hass, "same@example.com", {"http2": MagicMock()}, url="amazon.co.uk"
    )
    sensor = object.__new__(AlexaMediaNotificationSensor)
    sensor.hass = hass
    sensor._account = "same@example.com"
    sensor._client = SimpleNamespace(_login=SimpleNamespace(url="amazon.co.uk"))

    assert sensor.should_poll is False


class TestUpdateRecurringAlarm:
    """Test the _update_recurring_alarm method of AlexaMediaNotificationSensor.

    This class tests the fix for a critical bug where alarm.isoweekday was used
    instead of alarm.isoweekday() - missing the parentheses to actually call the
    method. Without the parentheses, the condition would compare a method object
    to integers, which would always be True, causing incorrect alarm scheduling.
    """

    def test_isoweekday_method_is_called_correctly(self) -> None:
        """Test that isoweekday() is called as a method, not accessed as attribute.

        This is a regression test for a bug where alarm.isoweekday was used instead
        of alarm.isoweekday(). Without the parentheses, a method object would be
        compared to integers in the recurrence set, which would never match,
        causing the while loop to run indefinitely or produce wrong results.

        The bug would manifest when:
        - An alarm is set to ON
        - The alarm has a recurring pattern (e.g., "every Monday")
        - The current alarm time is in the past
        - The current alarm day doesn't match the recurrence pattern

        With the bug, the condition `alarm.isoweekday not in recurrence` would
        always be True (method object never equals an integer), potentially
        causing infinite loops or incorrect alarm times.
        """
        # Create a minimal mock for the sensor
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"

        # Create a datetime that is a Wednesday (isoweekday() == 3)
        # and set it in the past so the while loop condition is met
        wednesday_in_past = datetime.datetime(2024, 1, 3, 8, 0, 0)  # Wednesday
        assert wednesday_in_past.isoweekday() == 3  # Verify it's Wednesday

        # Create recurrence that only allows Fridays (isoweekday 5)
        # This means the alarm should advance to the next Friday
        recurrence_fridays_only = {5}

        # Create the alarm notification data
        value = (
            "alarm_id",
            {
                "status": "ON",
                "alarmTime": wednesday_in_past,
                "type": "Alarm",
                "recurringPattern": "XXXX-WXX-5",  # Every Friday
            },
        )

        # Mock dt.now() to return a time after the alarm
        # so the condition `alarm < dt.now()` is True
        future_time = datetime.datetime(2024, 1, 10, 8, 0, 0)

        with (
            patch(
                "custom_components.alexa_media.sensor.dt.now", return_value=future_time
            ),
            patch(
                "custom_components.alexa_media.sensor.RECURRING_PATTERN_ISO_SET",
                {"XXXX-WXX-5": recurrence_fridays_only},
            ),
        ):
            result = sensor._update_recurring_alarm(value)

        # The alarm should have been advanced from Wednesday (Jan 3)
        # to Friday (Jan 5) since only Fridays are in the recurrence
        result_alarm = result[1]["alarmTime"]

        # With the fix: isoweekday() returns 3, which is not in {5},
        # so days are added until isoweekday() returns 5 (Friday)
        assert result_alarm.isoweekday() == 5, (
            f"Alarm should be on Friday (isoweekday 5), "
            f"but got isoweekday {result_alarm.isoweekday()}"
        )

        # Verify the alarm moved forward (not backward)
        assert result_alarm >= wednesday_in_past

    def test_recurring_alarm_advances_to_correct_weekday(self) -> None:
        """Test that a recurring alarm advances to the correct weekday."""
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"

        # Monday January 1, 2024
        monday = datetime.datetime(2024, 1, 1, 8, 0, 0)
        assert monday.isoweekday() == 1

        # Recurrence only on weekends (Saturday=6, Sunday=7)
        weekend_recurrence = {6, 7}

        value = (
            "alarm_id",
            {
                "status": "ON",
                "alarmTime": monday,
                "type": "Alarm",
                "recurringPattern": "XXXX-WE",  # Weekends
            },
        )

        future_time = datetime.datetime(2024, 1, 10, 8, 0, 0)

        with (
            patch(
                "custom_components.alexa_media.sensor.dt.now", return_value=future_time
            ),
            patch(
                "custom_components.alexa_media.sensor.RECURRING_PATTERN_ISO_SET",
                {"XXXX-WE": weekend_recurrence},
            ),
        ):
            result = sensor._update_recurring_alarm(value)

        result_alarm = result[1]["alarmTime"]

        # Should advance to Saturday (Jan 6, 2024)
        assert result_alarm.isoweekday() in {
            6,
            7,
        }, f"Alarm should be on weekend, but got isoweekday {result_alarm.isoweekday()}"
        assert result_alarm == datetime.datetime(2024, 1, 6, 8, 0, 0)

    def test_alarm_on_correct_day_not_modified(self) -> None:
        """Test that an alarm already on a correct day is not modified."""
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"

        # Friday January 5, 2024
        friday = datetime.datetime(2024, 1, 5, 8, 0, 0)
        assert friday.isoweekday() == 5

        # Recurrence includes Friday
        recurrence_with_friday = {5}

        value = (
            "alarm_id",
            {
                "status": "ON",
                "alarmTime": friday,
                "type": "Alarm",
                "recurringPattern": "XXXX-WXX-5",
            },
        )

        # Even with future time, alarm should not advance if it's already on correct day
        # Note: the loop only runs if alarm < dt.now(), so if alarm is in the past
        # but on correct day, it won't advance
        past_time = datetime.datetime(2024, 1, 4, 8, 0, 0)  # Thursday before alarm

        with (
            patch(
                "custom_components.alexa_media.sensor.dt.now", return_value=past_time
            ),
            patch(
                "custom_components.alexa_media.sensor.RECURRING_PATTERN_ISO_SET",
                {"XXXX-WXX-5": recurrence_with_friday},
            ),
        ):
            result = sensor._update_recurring_alarm(value)

        # Alarm should not be modified since it's in the future relative to now
        assert result[1]["alarmTime"] == friday

    def test_alarm_off_not_advanced(self) -> None:
        """Test that an alarm with status OFF is not advanced."""
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"

        wednesday = datetime.datetime(2024, 1, 3, 8, 0, 0)

        value = (
            "alarm_id",
            {
                "status": "OFF",  # Alarm is OFF
                "alarmTime": wednesday,
                "type": "Alarm",
                "recurringPattern": "XXXX-WXX-5",
            },
        )

        future_time = datetime.datetime(2024, 1, 10, 8, 0, 0)

        with (
            patch(
                "custom_components.alexa_media.sensor.dt.now", return_value=future_time
            ),
            patch(
                "custom_components.alexa_media.sensor.RECURRING_PATTERN_ISO_SET",
                {"XXXX-WXX-5": {5}},
            ),
        ):
            result = sensor._update_recurring_alarm(value)

        # Alarm should NOT be advanced since status is OFF
        assert result[1]["alarmTime"] == wednesday

    def test_alarm_without_recurrence_not_modified(self) -> None:
        """Test that an alarm without recurring pattern is not modified."""
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"

        wednesday = datetime.datetime(2024, 1, 3, 8, 0, 0)

        value = (
            "alarm_id",
            {
                "status": "ON",
                "alarmTime": wednesday,
                "type": "Alarm",
                # No recurringPattern
            },
        )

        future_time = datetime.datetime(2024, 1, 10, 8, 0, 0)

        with patch(
            "custom_components.alexa_media.sensor.dt.now", return_value=future_time
        ):
            result = sensor._update_recurring_alarm(value)

        # Alarm should NOT be advanced since there's no recurrence pattern
        assert result[1]["alarmTime"] == wednesday

    def test_reminder_type_handled(self) -> None:
        """Test that reminder type alarms are handled correctly."""
        sensor = object.__new__(AlexaMediaNotificationSensor)
        sensor._sensor_property = "alarmTime"  # Reminders also use alarmTime

        wednesday = datetime.datetime(2024, 1, 3, 8, 0, 0)

        value = (
            "reminder_id",
            {
                "status": "ON",
                "alarmTime": wednesday,
                "type": "Reminder",
                "recurringPattern": "XXXX-WXX-5",
            },
        )

        future_time = datetime.datetime(2024, 1, 10, 8, 0, 0)

        with (
            patch(
                "custom_components.alexa_media.sensor.dt.now", return_value=future_time
            ),
            patch(
                "custom_components.alexa_media.sensor.RECURRING_PATTERN_ISO_SET",
                {"XXXX-WXX-5": {5}},
            ),
        ):
            result = sensor._update_recurring_alarm(value)

        result_alarm = result[1]["alarmTime"]
        # Reminders should also be advanced correctly
        assert result_alarm.isoweekday() == 5


class TestNotificationSensorAvailability:
    """Test that notification sensors follow the media player's availability."""

    def test_available_tracks_client(self) -> None:
        """Test availability is read live from the client, not cached at init.

        Regression test: an Echo that was offline when Home Assistant started
        left its Next Alarm/Timer/Reminder sensors unavailable until the
        integration was reloaded, even after the device came back online.
        """
        client = SimpleNamespace(
            unique_id="SERIAL123", assumed_state=False, available=False
        )
        sensor = AlarmSensor(client, {}, "test@example.com")

        assert sensor.available is False

        client.available = True
        assert sensor.available is True

        client.available = False
        assert sensor.available is False

    def test_connection_change_writes_state(self) -> None:
        """Test a doppler connection change for this Echo writes the sensor state.

        With HTTP2 push enabled the sensor is not polled, so without this the
        new availability would not be recorded until some other event arrived.
        """
        client = SimpleNamespace(
            unique_id="SERIAL123",
            device_serial_number="SERIAL123",
            assumed_state=False,
            available=True,
        )
        sensor = AlarmSensor(client, {}, "test@example.com")

        def connection_change(serial, state="ONLINE"):
            return {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": serial},
                    "dopplerConnectionState": state,
                }
            }

        with patch.object(sensor, "schedule_update_ha_state") as mock_update:
            sensor._handle_event(connection_change("SERIAL123"))
            mock_update.assert_called_once_with(True)

            mock_update.reset_mock()
            # Another Echo's connection change, or a non-availability
            # player_state event, must not trigger an update
            sensor._handle_event(connection_change("OTHER"))
            sensor._handle_event(
                {
                    "player_state": {
                        "dopplerId": {"deviceSerialNumber": "SERIAL123"},
                        "volumeSetting": 50,
                    }
                }
            )
            sensor._handle_event({"player_state": None})
            mock_update.assert_not_called()


def test_alarm_event_carries_the_alarm_it_was_scheduled_for() -> None:
    """An alarm that already rang but is still ON must not ride on the next event."""
    client = SimpleNamespace(
        unique_id="SERIAL123",
        device_serial_number="SERIAL123",
        assumed_state=False,
    )
    sensor = AlarmSensor(client, {}, "test@example.com")
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.echo_next_alarm"
    sensor._attr_name = "Echo next alarm"
    now = datetime.datetime(2026, 12, 14, 8, 0, tzinfo=datetime.UTC)
    sensor._n_dict = {
        alarm_id: {
            "id": alarm_id,
            "type": "Alarm",
            "status": "ON",
            "version": "1",
            "date_time": now + datetime.timedelta(hours=hours),
        }
        for alarm_id, hours in (("rang", -2), ("upcoming", 2))
    }

    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch(
            "custom_components.alexa_media.sensor.async_track_point_in_utc_time"
        ) as track,
    ):
        sensor._process_raw_notifications()
    _, trigger, when = track.call_args.args
    trigger(when)

    assert when == now + datetime.timedelta(hours=2)
    event = sensor.hass.bus.fire.call_args.kwargs["event_data"]["event"]
    assert event == ("upcoming", sensor._n_dict["upcoming"])


def test_alarm_brief_lists_repeat_days() -> None:
    """Each alarm in brief lists the days it repeats on."""
    client = SimpleNamespace(unique_id="SERIAL123", assumed_state=False)
    sensor = AlarmSensor(client, {}, "test@example.com")
    sensor._all = [
        # recurringPattern only names the first of several days.
        (
            "a",
            {
                "id": "a",
                "recurringPattern": "XXXX-WXX-1",
                "rRuleData": {"byWeekDays": ["MO", "WE"]},
            },
        ),
        ("b", {"id": "b", "recurringPattern": "XXXX-WE"}),
        ("c", {"id": "c", "recurringPattern": None}),
    ]

    brief = sensor.extra_state_attributes["brief"]["all"]

    assert [entry["days"] for entry in brief] == [["mon", "wed"], ["sat", "sun"], []]


# The timer most timer tests set, as Amazon reports it and as a duration.
TEA_MS = 44000
TEA_DURATION = datetime.timedelta(milliseconds=TEA_MS)
# A refresh while that timer is still running, and one after its deadline.
BEFORE_DEADLINE = datetime.timedelta(seconds=20)
AFTER_DEADLINE = datetime.timedelta(seconds=50)


class _FakeScheduler:
    """Keep the callbacks passed to async_track_point_in_utc_time."""

    def __init__(self):
        self.pending = []

    def __call__(self, _hass, action, when):
        entry = (action, when)
        self.pending.append(entry)
        return lambda: entry in self.pending and self.pending.remove(entry)

    def run_pending(self):
        while self.pending:
            action, when = self.pending.pop(0)
            action(when)


def _timer_notifications(timers, status="ON", version="1"):
    """Return the notifications of a refresh holding the given timers."""
    return {
        timer_id: {
            "id": timer_id,
            "type": "Timer",
            "status": status,
            "version": version,
            "remainingTime": remaining,
        }
        for timer_id, remaining in timers.items()
    }


def _refresh_timers(sensor, timers, scheduler=None, status="ON", version="1"):
    """Process a notifications refresh holding the given timers."""
    _refresh_notifications(
        sensor, _timer_notifications(timers, status, version), scheduler
    )


def _refresh_notifications(sensor, notifications, scheduler=None):
    """Process a notifications refresh holding the given records."""
    sensor._n_dict = notifications
    with (
        patch(
            "custom_components.alexa_media.sensor.async_track_point_in_utc_time",
            scheduler or MagicMock(),
        ),
        patch(
            "custom_components.alexa_media.sensor.dt.utcnow",
            return_value=sensor._timestamp,
        ),
    ):
        sensor._process_raw_notifications()


def _timer_sensor(timers, scheduler=None):
    """Return a timer sensor that has processed the given notifications."""
    client = SimpleNamespace(
        unique_id="SERIAL123",
        device_serial_number="SERIAL123",
        assumed_state=False,
    )
    sensor = TimerSensor(client, {}, "test@example.com")
    sensor.hass = MagicMock()
    sensor._attr_name = "Echo next timer"
    sensor._timestamp = datetime.datetime(2026, 12, 13, 22, 0, tzinfo=datetime.UTC)
    _refresh_timers(sensor, timers, scheduler)
    return sensor


def test_timer_sensor_skips_finished_timer() -> None:
    """A finished timer left ON by Amazon must not hide a running one."""
    sensor = _timer_sensor({"finished": 0, "running": TEA_MS})

    assert sensor._next["id"] == "running"
    assert sensor.native_value == sensor._timestamp + TEA_DURATION


def test_timer_sensor_with_only_finished_timers_has_no_value() -> None:
    """With no time left on any timer the sensor has no next timer."""
    sensor = _timer_sensor({"finished": 0})

    assert sensor._next is None
    assert sensor.native_value is None
    assert sensor._status == "OFF"


def _fired_timer_ids(sensor):
    """Return the ids of the timers whose events were fired."""
    return [
        call.kwargs["event_data"]["event"][1]["id"]
        for call in sensor.hass.bus.fire.call_args_list
    ]


@pytest.mark.parametrize(
    ("before", "after", "events"),
    [
        ({"tea": TEA_MS}, {"tea": 0}, ["tea"]),
        ({"tea": TEA_MS, "pasta": 60000}, {"tea": 0, "pasta": 16000}, ["tea", "pasta"]),
    ],
)
def test_timer_reaching_zero_before_its_callback_still_fires_once(
    before, after, events
) -> None:
    """A refresh that already shows the timer at zero must not drop its event."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor(before, scheduler)

    _refresh_timers(sensor, after, scheduler)
    _refresh_timers(sensor, after, scheduler)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == sorted(events)


def test_kept_events_carry_their_own_timer() -> None:
    """Each kept event reports the timer that ran out, not the first active one."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000, "egg": 90000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 16000, "egg": 46000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0, "egg": 30000}, scheduler)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == ["egg", "pasta", "tea"]


@pytest.mark.parametrize(
    ("later", "status", "events"),
    [
        ({"pasta": 16000}, "ON", ["pasta"]),
        ({}, "ON", []),
        ({"tea": 0, "pasta": 16000}, "OFF", []),
        ({"tea": 30000, "pasta": 16000}, "ON", ["pasta"]),
    ],
)
def test_timer_at_zero_then_removed_stopped_or_restarted(later, status, events) -> None:
    """A kept event is dropped once its timer is no longer ON at zero."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 16000}, scheduler)

    _refresh_timers(sensor, later, scheduler, status)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == sorted(events)
    assert not sensor._expired_trackers


@pytest.mark.parametrize(
    ("after", "status"),
    [({}, "ON"), ({"tea": 30000}, "OFF")],
)
def test_cancelled_timer_does_not_fire_its_event(after, status) -> None:
    """A timer the user cancels must not fire its event later."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    _refresh_timers(sensor, after, scheduler, status)
    scheduler.run_pending()

    sensor.hass.bus.fire.assert_not_called()


@pytest.mark.parametrize("success", [False, True])
def test_in_flight_timer_delete_holds_due_event(success) -> None:
    """A due callback waits for the deletion outcome; unrelated timers can fire."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == []
    _refresh_timers(sensor, {"tea": 0, "pasta": 16000}, scheduler)
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["pasta"]

    sensor.finish_timer_cancellation(pending, success=success)

    assert _fired_timer_ids(sensor) == (["pasta"] if success else ["pasta", "tea"])


@pytest.mark.parametrize("outcome", ["removed", "present", "replaced", "timeout"])
def test_ambiguous_timer_delete_reconciles_held_event(outcome) -> None:
    """Only a fresh read or the bounded fallback resolves a lost response."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    unsubscribe = MagicMock()
    with (
        patch("custom_components.alexa_media.sensor.monotonic", return_value=100),
        patch(
            "custom_components.alexa_media.sensor.async_call_later",
            return_value=unsubscribe,
        ) as later,
    ):
        sensor.finish_timer_cancellation(pending, success=None)
    assert _fired_timer_ids(sensor) == []
    assert later.call_args.args[1] == 60
    timeout = later.call_args.args[2]
    account = {"notifications_read_started": 99, "notifications": {}}
    with (
        patch.object(sensor, "_runtime_data", return_value=account),
        patch.object(sensor, "schedule_update_ha_state"),
    ):
        # An in-flight read that started before the lost response cannot
        # confirm a deletion, even when it omits the timer.
        sensor._handle_event({"notifications_refreshed": True})
        assert _fired_timer_ids(sensor) == []
        unsubscribe.assert_not_called()
        if outcome == "timeout":
            timeout(None)
        else:
            account["notifications_read_started"] = 101
            if outcome != "removed":
                account["notifications"] = {
                    "SERIAL123": {
                        "Timer": _timer_notifications(
                            {"tea": 0}, version="2" if outcome == "replaced" else "1"
                        )
                    }
                }
            sensor._handle_event({"notifications_refreshed": True})
            unsubscribe.assert_called_once_with()
        timeout(None)  # A late timeout callback cannot release the event again.
        sensor._handle_event({"notifications_refreshed": True})
    assert _fired_timer_ids(sensor) == (
        ["tea"] if outcome in ("present", "timeout") else []
    )
    assert not sensor._pending_timer_cancellations


@pytest.mark.parametrize("success", [False, True])
def test_retry_ambiguous_timer_delete_preserves_gate(success) -> None:
    """A retry must retain the original held event until it finishes."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    timer = sensor._next.copy()
    pending = sensor.begin_timer_cancellation(timer)
    scheduler.run_pending()
    unsubscribe = MagicMock()
    with patch(
        "custom_components.alexa_media.sensor.async_call_later",
        return_value=unsubscribe,
    ) as later:
        sensor.finish_timer_cancellation(pending, success=None)
    assert sensor.begin_timer_cancellation(timer) is pending
    unsubscribe.assert_called_once_with()
    later.call_args.args[2](None)
    assert _fired_timer_ids(sensor) == []
    sensor.finish_timer_cancellation(pending, success=success)
    assert _fired_timer_ids(sensor) == ([] if success else ["tea"])


@pytest.mark.parametrize("remaining", [TEA_MS, TEA_MS - 1000])
def test_ambiguous_versionless_delete_retires_marker_before_restart(remaining) -> None:
    """A coalesced removal and restart must not inherit the old callback or marker."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    old_callback, deadline = scheduler.pending[0]
    pending = sensor.begin_timer_cancellation(sensor._next)
    unsubscribe = MagicMock()
    with (
        patch("custom_components.alexa_media.sensor.monotonic", return_value=100),
        patch(
            "custom_components.alexa_media.sensor.async_call_later",
            return_value=unsubscribe,
        ),
    ):
        sensor.finish_timer_cancellation(pending, success=None)

    account = {"notifications_read_started": 101, "notifications": {}}
    with (
        patch.object(sensor, "_runtime_data", return_value=account),
        patch.object(sensor, "schedule_update_ha_state"),
    ):
        sensor._handle_event({"notifications_refreshed": True})
        # The published read is fresh, but the queued sensor update has
        # not processed the removal yet.
        assert sensor._all[0][1]["id"] == "tea"
        assert not sensor._pending_timer_cancellations
        assert ("tea", None) not in sensor._cancelled_timer_runs
        assert not scheduler.pending
        unsubscribe.assert_called_once_with()

        # Only the restarted record reaches the sensor update.
        _refresh_timers(sensor, {"tea": remaining}, scheduler, version=None)
        assert len(scheduler.pending) == 1
        old_callback(deadline)
        sensor.hass.bus.fire.assert_not_called()
        scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]


def test_timer_cancellation_does_not_schedule_recovery_without_hass() -> None:
    """An unregistered sensor must not retain or schedule cancellation tracking."""
    sensor = _timer_sensor({"tea": TEA_MS})
    timer = sensor._next.copy()
    pending = sensor.begin_timer_cancellation(timer)
    sensor.hass = None
    with patch("custom_components.alexa_media.sensor.async_call_later") as later:
        sensor.finish_timer_cancellation(pending, success=None)
        assert sensor.begin_timer_cancellation(timer) is None
        later.assert_not_called()
    assert not sensor._pending_timer_cancellations


@pytest.mark.parametrize("finish_before_restart", [False, True])
def test_in_flight_versionless_delete_does_not_hold_successor(
    finish_before_restart,
) -> None:
    """A timer restarted after disappearance does not inherit a pending write."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == []
    _refresh_timers(sensor, {}, scheduler, version=None)
    if finish_before_restart:
        sensor.finish_timer_cancellation(pending, success=True)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    scheduler.run_pending()
    if not finish_before_restart:
        sensor.finish_timer_cancellation(pending, success=True)

    assert _fired_timer_ids(sensor) == ["tea"]


@pytest.mark.parametrize("retained", [False, True])
def test_acknowledged_timer_delete_suppresses_pending_event(retained) -> None:
    """An acknowledged delete wins even while a stale callback is pending."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    cancelled = sensor._next.copy()
    if retained:
        _refresh_timers(sensor, {"tea": 0, "pasta": 16000}, scheduler)

    sensor.mark_timer_cancelled(cancelled)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == (["pasta"] if retained else [])


def test_versionless_timer_delete_does_not_suppress_restarted_run() -> None:
    """A queued callback stays suppressed after its marker is retired."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    # Capture a callback that was already queued when the timer was cancelled.
    old_callback, deadline = scheduler.pending[0]
    sensor.mark_timer_cancelled(sensor._next)
    # An unchanged or updated stale record must not rearm the cancelled run.
    _refresh_timers(sensor, {"tea": 30000}, scheduler, version=None)
    assert not scheduler.pending
    _refresh_timers(sensor, {}, scheduler, version=None)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    old_callback(deadline)
    scheduler.run_pending()
    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {}, scheduler, version=None)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["tea", "tea"]


def test_delete_finished_timer_preserves_completion() -> None:
    """Deleting a visible zero-time timer is cleanup, not cancellation."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 16000}, scheduler)
    finished = sensor._timer_at_zero("tea")
    sensor.mark_timer_cancelled(finished)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == ["pasta", "tea"]


@pytest.mark.parametrize("observed_zero", [False, True])
@pytest.mark.parametrize("repeat_zero", [False, True])
@pytest.mark.parametrize("stopped", [False, True])
def test_finished_timer_cleanup_survives_refresh(
    observed_zero, repeat_zero, stopped
) -> None:
    """Deleting a finished timer must preserve its original due callback."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    deadline = scheduler.pending[0][1]
    finished = {**sensor._next, "remainingTime": 0}
    if observed_zero:
        _refresh_timers(sensor, {"tea": 0}, scheduler)

    pending = sensor.begin_timer_cancellation(finished)
    sensor.finish_timer_cancellation(pending, success=True)
    if repeat_zero:
        _refresh_timers(sensor, {"tea": 0}, scheduler)
    if stopped:
        _refresh_timers(sensor, {"tea": 0}, scheduler, status="OFF")
    _refresh_timers(sensor, {}, scheduler)

    assert [when for _, when in scheduler.pending] == [deadline]
    assert not sensor._cancelled_timer_runs
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]
    assert not sensor._cleanup_retained_timers


def test_released_old_timer_event_does_not_forget_newer_run() -> None:
    """A refused deletion releases an old run without rearming a newer one."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    assert not _fired_timer_ids(sensor)

    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version="2")
    scheduler.run_pending()
    sensor.finish_timer_cancellation(pending, success=False)
    for version in ("2", "1"):
        _refresh_timers(sensor, {"tea": 0}, scheduler, version=version)
        _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=version)
        scheduler.run_pending()

    assert [
        call.kwargs["event_data"]["event"][1]["version"]
        for call in sensor.hass.bus.fire.call_args_list
    ] == ["2", "1"]


def test_acknowledged_timer_delete_does_not_suppress_new_run() -> None:
    """Only the deleted version is suppressed."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    sensor.mark_timer_cancelled(sensor._next)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version="2")
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]


@pytest.mark.parametrize("ran_before_refresh", [True, False])
def test_timer_reaching_zero_after_its_deadline_fires_once(
    ran_before_refresh,
) -> None:
    """A refresh after the deadline leaves the due callback alone."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    if ran_before_refresh:
        scheduler.run_pending()
    _refresh_timers(sensor, {"tea": 0}, scheduler)
    scheduler.run_pending()

    assert sensor.hass.bus.fire.call_count == 1
    assert not sensor._expired_trackers


def _two_timers_at_zero(scheduler):
    """Return a sensor where two timers reached zero before their callbacks."""
    sensor = _timer_sensor({"tea": 2000, "pasta": 3000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 1000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler)
    return sensor


def test_two_timers_reaching_zero_each_fire_once() -> None:
    """Each timer that reaches zero keeps its own pending event."""
    scheduler = _FakeScheduler()
    sensor = _two_timers_at_zero(scheduler)
    # Kept events touch _expired_trackers, so they must run on the event loop.
    assert all(is_callback(action) for action, _ in scheduler.pending)

    scheduler.run_pending()
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler)
    scheduler.run_pending()

    assert sensor.hass.bus.fire.call_count == 2
    assert not sensor._expired_trackers


async def test_removing_sensor_cancels_every_pending_timer_event() -> None:
    """Removing the entity cancels the events of all timers that reached zero."""
    scheduler = _FakeScheduler()
    sensor = _two_timers_at_zero(scheduler)
    sensor._listener = MagicMock()

    await sensor.async_will_remove_from_hass()
    scheduler.run_pending()

    sensor.hass.bus.fire.assert_not_called()


@pytest.mark.parametrize(
    "timers",
    [
        # pasta was never the next timer.
        [{"tea": 44000, "pasta": 45000}],
        # pasta was the next timer until tea was set.
        [{"pasta": 60000}, {"tea": 10000, "pasta": 59000}],
    ],
)
def test_timer_reaching_zero_while_not_next_fires_once(timers) -> None:
    """A timer that runs out while another one is next still fires its event."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor(timers[0], scheduler)
    for later in timers[1:]:
        _refresh_timers(sensor, later, scheduler)
    scheduler.run_pending()

    sensor._timestamp += datetime.timedelta(seconds=70)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == ["pasta", "tea"]


def test_timer_without_id_reaching_zero_is_processed() -> None:
    """A timer record without an id must not break the refresh at zero."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    timer = {"type": "Timer", "status": "ON", "version": "1"}

    for remaining in (44000, 0):
        sensor._n_dict = {"idx-1": {**timer, "remainingTime": remaining}}
        with (
            patch(
                "custom_components.alexa_media.sensor.async_track_point_in_utc_time",
                scheduler,
            ),
            patch(
                "custom_components.alexa_media.sensor.dt.utcnow",
                return_value=sensor._timestamp,
            ),
        ):
            sensor._process_raw_notifications()

    assert sensor._next is None
    assert sensor.native_value is None
    assert not sensor._expired_trackers


def test_timer_under_half_a_second_is_still_scheduled() -> None:
    """A timer about to end keeps its sub-second deadline and event."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 400}, scheduler)

    assert sensor._next["id"] == "tea"
    deadline = sensor._timestamp + datetime.timedelta(milliseconds=400)
    assert sensor.native_value == deadline
    assert scheduler.pending[0][1] == deadline
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]


def test_timer_keeps_millisecond_precision() -> None:
    """A timer duration is not rounded to the nearest whole second."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 1440}, scheduler)

    deadline = sensor._timestamp + datetime.timedelta(milliseconds=1440)
    assert sensor.native_value == deadline
    assert scheduler.pending[0][1] == deadline


def test_kept_event_keeps_its_registered_deadline() -> None:
    """A later read of an unchanged timer must not move its pending event."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    registered = scheduler.pending[0][1]
    displayed = sensor.native_value
    assert registered == sensor._timestamp + TEA_DURATION

    sensor._timestamp += BEFORE_DEADLINE
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler)
    assert sensor.native_value == displayed
    _refresh_timers(sensor, {"tea": 0}, scheduler)

    assert [when for _, when in scheduler.pending] == [registered]


def test_timer_removed_after_deadline_still_fires_once() -> None:
    """A refresh omitting a due timer must not cancel its pending event."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == ["pasta", "tea"]
    assert not sensor._deadline_retained_timers


@pytest.mark.parametrize("status", ["OFF", "PAUSED"])
def test_due_timer_reported_stopped_does_not_fire(status) -> None:
    """A timer still reported as stopped must cancel its due callback."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"tea": 0}, scheduler, status)

    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()
    assert not sensor._expired_trackers
    assert not sensor._deadline_retained_timers


def test_due_timer_restarted_does_not_fire_the_old_run() -> None:
    """A timer restarted after its deadline only fires its new run."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"tea": 30000}, scheduler, version="2")
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["tea"]
    fired = sensor.hass.bus.fire.call_args.kwargs["event_data"]["event"][1]
    assert fired["version"] == "2"
    assert not sensor._expired_trackers
    assert not sensor._deadline_retained_timers


def test_timer_without_id_after_deadline_does_not_raise() -> None:
    """A timer without an id must not break deadline retention after it passes."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    timer = {"type": "Timer", "status": "ON", "version": "1"}
    _refresh_notifications(
        sensor, {"idx-1": {**timer, "remainingTime": TEA_MS}}, scheduler
    )

    sensor._timestamp += AFTER_DEADLINE
    _refresh_notifications(sensor, {"idx-1": {**timer, "remainingTime": 0}}, scheduler)
    assert not scheduler.pending
    scheduler.run_pending()

    assert sensor._next is None
    assert not sensor._expired_trackers
    assert not sensor._deadline_retained_timers
    assert not sensor._expired_timer_versions
    sensor.hass.bus.fire.assert_not_called()


def test_timer_at_zero_handles_missing_id_and_non_timer() -> None:
    """The zero-time helper rejects missing ids and non-timer sensors."""
    sensor = _timer_sensor({"tea": TEA_MS})
    assert sensor._timer_at_zero(None) is None
    sensor._type = "Alarm"
    assert sensor._timer_at_zero("tea") is None


def test_due_timer_reported_zero_with_new_version_cancels_old_callback() -> None:
    """A zero report for a newer run must not let the old callback fire."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    _refresh_timers(sensor, {"tea": 0}, scheduler, version="2")
    scheduler.run_pending()

    sensor.hass.bus.fire.assert_not_called()
    assert not sensor._expired_trackers
    assert not sensor._expired_timer_versions


def test_retained_timer_replaced_at_zero_after_same_version_cancels_old_run() -> None:
    """A superseded zero run cancels the callback after a same-version zero."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 60000}, scheduler, version="2")
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["pasta"]
    assert not sensor._deadline_retained_timers
    assert not sensor._expired_timer_versions
    assert not sensor._expired_trackers


def test_deadline_retained_timer_reappearing_at_same_zero_version_fires_once() -> None:
    """A retained callback survives a same-version zero report and fires once."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 60000}, scheduler)
    assert "tea" in sensor._expired_trackers

    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == ["pasta", "tea"]
    assert not sensor._expired_trackers
    assert not sensor._expired_timer_versions


def test_deadline_retained_timer_replaced_by_new_zero_run_is_cancelled() -> None:
    """A new zero-time run must not let the retained old callback fire."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    assert sensor._deadline_retained_timers == {"tea": "1"}

    _refresh_timers(sensor, {"tea": 0, "pasta": 60000}, scheduler, version="2")
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["pasta"]
    assert not sensor._deadline_retained_timers
    assert not sensor._expired_trackers


def test_retained_timer_reappearing_at_zero_cancels_on_removal() -> None:
    """A retained timer reported at zero again must be cancelled if later removed."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    assert sensor._deadline_retained_timers == {"tea": "1"}

    _refresh_timers(sensor, {"tea": 0, "pasta": 60000}, scheduler)
    assert not sensor._deadline_retained_timers
    assert "tea" in sensor._expired_trackers

    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["pasta"]
    assert not sensor._expired_trackers


async def test_removing_sensor_clears_deadline_retained_event() -> None:
    """Removing the entity cancels a timer event retained after omission."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    assert sensor._deadline_retained_timers == {"tea": "1"}

    sensor._listener = MagicMock()
    await sensor.async_will_remove_from_hass()
    scheduler.run_pending()

    assert not sensor._deadline_retained_timers
    assert not sensor._expired_trackers
    assert not sensor._expired_timer_versions
    sensor.hass.bus.fire.assert_not_called()


def test_fired_timer_deadline_does_not_move_on_unchanged_refresh() -> None:
    """A stale unchanged payload cannot move the deadline after it fired."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    displayed = sensor.native_value
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]

    sensor._timestamp += BEFORE_DEADLINE
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler)

    assert sensor.native_value == displayed
    assert not scheduler.pending


def test_fired_timer_event_is_not_rearmed() -> None:
    """A stale reading after the event fired must not fire it again."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    scheduler.run_pending()

    sensor._timestamp += BEFORE_DEADLINE
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler)
    assert not scheduler.pending
    _refresh_timers(sensor, {"tea": 0}, scheduler)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["tea"]


@pytest.mark.parametrize(
    ("version", "events"),
    [
        # A stale reading of the run that already fired.
        ("1", ["pasta", "tea"]),
        # tea was restarted, which bumps its version.
        ("2", ["pasta", "tea", "tea"]),
    ],
)
def test_fired_timer_event_is_not_repeated_after_next_timer_changes(
    version, events
) -> None:
    """A stale reading must not fire a timer again once another timer is next."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 44000}, scheduler)
    scheduler.run_pending()

    sensor._timestamp += datetime.timedelta(seconds=20)
    _refresh_timers(sensor, {"tea": 44000, "pasta": 10000}, scheduler, version=version)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler, version=version)
    scheduler.run_pending()

    assert sorted(_fired_timer_ids(sensor)) == events


@pytest.mark.parametrize(
    ("version", "events"),
    [
        # The run that already fired reports time left again.
        ("1", ["tea"]),
        # tea was restarted, which bumps its version.
        ("2", ["tea", "tea"]),
    ],
)
def test_rescheduled_timer_event_fires_once_per_run(version, events) -> None:
    """A run that already fired is not fired again by a new deadline."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 44000}, scheduler)
    scheduler.run_pending()

    sensor._timestamp += datetime.timedelta(seconds=20)
    _refresh_timers(sensor, {"tea": 0}, scheduler)
    _refresh_timers(sensor, {"tea": 30000}, scheduler, version=version)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == events


@pytest.mark.parametrize(
    "snapshot",
    [
        # tea is still reported, but no longer ON.
        _timer_notifications({"tea": 0}, status="OFF"),
        # tea is left out of the refresh.
        _timer_notifications({"pasta": 60000}),
        # The refresh holds no notifications at all.
        None,
    ],
)
def test_fired_timer_event_survives_refresh_without_the_timer(snapshot) -> None:
    """A stale reading after a refresh without the timer must not fire it again."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 44000}, scheduler)
    scheduler.run_pending()

    sensor._timestamp += datetime.timedelta(seconds=20)
    _refresh_notifications(sensor, snapshot, scheduler)
    scheduler.pending.clear()
    _refresh_timers(sensor, {"tea": 30000}, scheduler)
    scheduler.run_pending()
    _refresh_timers(sensor, {"tea": 0}, scheduler)

    assert _fired_timer_ids(sensor) == ["tea"]


def _superseded_timers(sensor, timers, version="1", published=None):
    """Deliver the timers of a response that was not published."""
    snapshot = {"SERIAL123": {"Timer": _timer_notifications(timers, version=version)}}
    with patch(
        "custom_components.alexa_media.sensor.get_account",
        return_value={
            "config_entry": SimpleNamespace(entry_id="entry"),
            "notifications": {"SERIAL123": {"Timer": published or {}}},
        },
    ):
        sensor._handle_event(
            {"superseded_notifications": snapshot, "config_entry_id": "entry"}
        )


def test_superseded_completion_stays_with_its_config_entry() -> None:
    """Another site with the same email and timer ignores the late response."""
    hass = MagicMock()
    accounts = {}
    sensors = {}
    for url in ("amazon.com", "amazon.co.uk"):
        accounts[url] = install_account(hass, "test@example.com", {}, url=url)
        sensors[url] = _timer_sensor({"tea": TEA_MS, "pasta": 30000})
        sensors[url]._client._login = SimpleNamespace(url=url)
        sensors[url].hass = hass
    snapshot = {"SERIAL123": {"Timer": _timer_notifications({"tea": 0})}}
    us, uk = (
        {
            "superseded_notifications": snapshot,
            "config_entry_id": account.config_entry.entry_id,
        }
        for account in accounts.values()
    )

    sensors["amazon.co.uk"]._handle_event(us)
    assert _fired_timer_ids(sensors["amazon.co.uk"]) == []

    sensors["amazon.com"]._handle_event(us)
    sensors["amazon.com"]._handle_event(us)
    assert _fired_timer_ids(sensors["amazon.com"]) == ["tea"]

    # The sibling's response did not use up this entry's run.
    sensors["amazon.co.uk"]._handle_event(uk)
    assert _fired_timer_ids(sensors["amazon.co.uk"]) == ["tea", "tea"]


def test_acknowledged_timer_delete_suppresses_superseded_completion() -> None:
    """A delayed response at zero must not resurrect a cancelled run."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})
    sensor.mark_timer_cancelled(
        next(timer for _, timer in sensor._all if timer["id"] == "tea")
    )
    _superseded_timers(sensor, {"tea": 0})
    assert _fired_timer_ids(sensor) == []


@pytest.mark.parametrize(
    ("restarted_status", "version", "events"),
    [
        (None, "1", ["tea"]),
        ("ON", "1", []),
        ("OFF", "1", []),
        ("ON", "2", ["tea"]),
    ],
)
def test_superseded_completion_needs_the_run_last_seen_running(
    restarted_status, version, events
) -> None:
    """A later restart or cancel retires the older run, even once it is omitted."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000}, scheduler)
    if restarted_status:
        _refresh_timers(
            sensor, {"tea": TEA_MS}, scheduler, status=restarted_status, version="2"
        )
    _refresh_timers(sensor, {"pasta": 30000}, scheduler)

    _superseded_timers(sensor, {"tea": 0}, version=version)
    _superseded_timers(sensor, {"tea": 0}, version=version)

    assert _fired_timer_ids(sensor) == events


@pytest.mark.parametrize(
    ("status", "version", "remaining", "events"),
    [
        ("ON", "1", 0, ["tea"]),
        ("ON", "2", 0, []),
        ("OFF", "1", 0, []),
        ("ON", "1", TEA_MS, []),
    ],
)
def test_superseded_completion_yields_to_the_published_snapshot(
    status, version, remaining, events
) -> None:
    """A published record the sensor has not processed yet still wins."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})
    published = _timer_notifications({"tea": remaining}, status, version)

    _superseded_timers(sensor, {"tea": 0}, published=published)

    assert _fired_timer_ids(sensor) == events


@pytest.mark.parametrize("remaining", [None, "missing"])
def test_superseded_completion_needs_an_explicit_zero(remaining) -> None:
    """A record without a remaining time does not show that the timer finished."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})
    timers = _timer_notifications({"tea": remaining})
    if remaining == "missing":
        del timers["tea"]["remainingTime"]

    with patch(
        "custom_components.alexa_media.sensor.get_account",
        return_value={"config_entry": SimpleNamespace(entry_id="entry")},
    ):
        sensor._handle_event(
            {
                "superseded_notifications": {"SERIAL123": {"Timer": timers}},
                "config_entry_id": "entry",
            }
        )

    assert _fired_timer_ids(sensor) == []


@pytest.mark.parametrize("remaining", [False, float("nan"), float("-inf")])
def test_superseded_completion_rejects_malformed_remaining_time(remaining) -> None:
    """A malformed remaining time neither fires nor consumes the run."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})

    _superseded_timers(sensor, {"tea": remaining})

    assert _fired_timer_ids(sensor) == []

    _superseded_timers(sensor, {"tea": 0})
    _superseded_timers(sensor, {"tea": 0})

    assert _fired_timer_ids(sensor) == ["tea"]


def test_superseded_completion_accepts_a_huge_negative_integer() -> None:
    """An integer too large for a float is still compared as a number."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})

    _superseded_timers(sensor, {"tea": -(10**309)})
    assert _fired_timer_ids(sensor) == ["tea"]
    _superseded_timers(sensor, {"tea": 0})

    assert _fired_timer_ids(sensor) == ["tea"]


@pytest.mark.parametrize(
    ("status", "version", "remaining", "late_version", "events"),
    [
        ("ON", "2", TEA_MS, "1", []),
        ("OFF", "2", 0, "1", []),
        ("PAUSED", "1", TEA_MS, "1", []),
        ("ON", "2", TEA_MS, "2", ["tea"]),
    ],
)
def test_superseded_completion_sees_snapshots_not_processed_yet(
    status, version, remaining, late_version, events
) -> None:
    """A published change counts even if the next snapshot omits the timer."""
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 30000})
    sensor.schedule_update_ha_state = MagicMock()
    for timers in (_timer_notifications({"tea": remaining}, status, version), {}):
        with patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value={"notifications": {"SERIAL123": {"Timer": timers}}},
        ):
            sensor._handle_event({"notifications_refreshed": True})

    _superseded_timers(sensor, {"tea": 0}, version=late_version)

    assert _fired_timer_ids(sensor) == events


def test_timer_without_version_fires_every_run() -> None:
    """Without a version a restart cannot be told from a stale reading."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": 44000}, scheduler, version=None)
    scheduler.run_pending()

    sensor._timestamp += datetime.timedelta(seconds=20)
    _refresh_timers(sensor, {"tea": 0}, scheduler, version=None)
    _refresh_timers(sensor, {"tea": 30000}, scheduler, version=None)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["tea", "tea"]


def test_timer_events_without_id_all_fire() -> None:
    """Timers without an id are not taken for the same run."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 44000}, scheduler)
    sensor.hass.bus.fire.reset_mock()
    first = ("0", {"type": "Timer", "version": "1"})
    second = ("1", {"type": "Timer", "version": "1"})

    sensor._trigger_timer_event(sensor._timestamp, first)
    sensor._trigger_timer_event(sensor._timestamp, second)

    assert sensor.hass.bus.fire.call_count == 2


def test_due_timer_event_can_still_be_cancelled() -> None:
    """A callback that is due but has not run stays cancellable."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"tea": 0}, scheduler)

    _refresh_timers(sensor, {}, scheduler)
    scheduler.run_pending()

    sensor.hass.bus.fire.assert_not_called()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"value": 28.5, "scale": "CELSIUS"}, 28.5),
        ({"value": 72, "scale": "FAHRENHEIT"}, 72),
        ({"value": 300, "scale": "KELVIN"}, 300),
        ({"value": -280, "scale": "CELSIUS"}, None),
        ({"value": "-280", "scale": "CELSIUS"}, None),
        ({"value": -460, "scale": "FAHRENHEIT"}, None),
        ({"value": -1, "scale": "KELVIN"}, None),
        ({"value": -280}, -280),
        ({"value": -280, "scale": []}, -280),
        ({"value": -280, "scale": {}}, -280),
        ({"value": "n/a", "scale": "CELSIUS"}, "n/a"),
        ({"scale": "CELSIUS"}, None),
        (None, None),
    ],
)
def test_temperature_sensor_get_value(value, expected) -> None:
    """Readings below absolute zero are treated as no reading."""
    sensor = object.__new__(TemperatureSensor)
    sensor._debug = False
    sensor._device_name = "Echo"
    assert sensor._get_temperature_value(value) == expected


def test_temperature_sensor_update_ignores_impossible_value() -> None:
    """A coordinator update with a reading below absolute zero sets no value."""
    sensor = object.__new__(TemperatureSensor)
    sensor._debug = False
    sensor._device_name = "Echo"
    sensor.coordinator = object()
    sensor.alexa_entity_id = "temperature"
    sensor._attr_native_value = 27.6

    with (
        patch(
            "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
            return_value={"value": -280, "scale": "CELSIUS"},
        ),
        patch(
            "custom_components.alexa_media.sensor.CoordinatorEntity._handle_coordinator_update"
        ),
    ):
        sensor._handle_coordinator_update()

    assert sensor._attr_native_value is None


def _send_timer_delete_push(sensor, notification_id, event_type="DELETE") -> None:
    """Send a notification_update push to one timer sensor."""
    sensor.schedule_update_ha_state = MagicMock()
    sensor._handle_event(
        {
            "notification_update": {
                "dopplerId": {"deviceSerialNumber": "SERIAL123"},
                "eventType": event_type,
                "notificationId": notification_id,
            }
        }
    )


def test_delete_push_cancels_pending_timer_event() -> None:
    """An external DELETE push cancels the scheduled timer callback."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    _send_timer_delete_push(sensor, "tea")

    assert not scheduler.pending
    assert ("tea", "1") in sensor._cancelled_timer_runs
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


@pytest.mark.parametrize(
    "record",
    [
        {
            "type": "Timer",
            "status": "ON",
            "version": "1",
            "remainingTime": TEA_MS,
        },
        {
            "notificationIndex": "idx-1",
            "type": "Timer",
            "status": "ON",
            "version": "1",
            "remainingTime": TEA_MS,
        },
    ],
)
def test_delete_push_cancels_idless_timer_by_index(record) -> None:
    """DELETE matching by index or dict key cancels an id-less timer."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(sensor, {"idx-1": record}, scheduler)
    assert scheduler.pending

    _send_timer_delete_push(sensor, "idx-1")

    assert not scheduler.pending
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


def test_delete_push_matches_notification_index_for_id_timer() -> None:
    """DELETE can identify a timer by its notification index when it has an id."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )

    _send_timer_delete_push(sensor, "idx-1")

    assert not scheduler.pending
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


def test_delete_push_after_omission_cancels_retained_timer_event() -> None:
    """A late DELETE push cancels a callback retained when omitted at deadline."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)

    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"pasta": 60000}, scheduler)
    assert sensor._deadline_retained_timers == {"tea": "1"}

    _send_timer_delete_push(sensor, "tea")

    assert not sensor._deadline_retained_timers
    assert not sensor._expired_trackers
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["pasta"]


def test_delete_push_during_pending_delete_is_processed_once() -> None:
    """A DELETE push during delete_timer settles the pending gate once."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == []

    _send_timer_delete_push(sensor, "tea")
    assert not sensor._pending_timer_cancellations
    # The service finally-block finishes the same pending object afterwards.
    sensor.finish_timer_cancellation(pending, success=False)

    assert _fired_timer_ids(sensor) == []
    assert not sensor._pending_timer_cancellations
    assert ("tea", "1") in sensor._cancelled_timer_runs


def test_delete_push_alias_survives_snapshot_identity_change() -> None:
    """A suppressed snapshot records its new index for later id-less reads."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    _send_timer_delete_push(sensor, "tea")

    _refresh_notifications(
        sensor,
        {
            "idx-2": {
                "id": "tea",
                "notificationIndex": "idx-2",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 30000,
            }
        },
        scheduler,
    )
    assert sensor._is_timer_cancelled({"notificationIndex": "idx-2", "version": "1"})

    _refresh_notifications(
        sensor,
        {
            "idx-2": {
                "notificationIndex": "idx-2",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 20000,
            }
        },
        scheduler,
    )
    assert not scheduler.pending
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


def test_delete_push_ignores_non_delete_unrelated_and_non_timer() -> None:
    """Only matching timer DELETE pushes cancel a pending callback."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)

    _send_timer_delete_push(sensor, "tea", event_type="UPDATE")
    _send_timer_delete_push(sensor, "missing")
    sensor._type = "Alarm"
    _send_timer_delete_push(sensor, "tea")
    sensor._type = "Timer"
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["tea"]


def test_cancelled_next_timer_clears_tracker_after_cancelling_old_handle() -> None:
    """Skipping a canceled replacement leaves no stale tracker handle."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"pasta": 60000}, scheduler)
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "version": "1", "remainingTime": 30000}
    )

    _refresh_timers(sensor, {"tea": 30000}, scheduler, version="1")

    assert sensor._tracker is None
    assert not scheduler.pending


def test_delete_push_cancels_retained_timer_matched_by_notification_index() -> None:
    """A retained timer keeps its original index and run version for DELETE."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            },
            "pasta-1": {
                "id": "pasta",
                "notificationIndex": "pasta-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 60000,
            },
        },
        scheduler,
    )
    sensor._timestamp += AFTER_DEADLINE
    _refresh_notifications(
        sensor,
        {
            "pasta-1": {
                "id": "pasta",
                "notificationIndex": "pasta-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 60000,
            }
        },
        scheduler,
    )
    assert sensor._deadline_retained_timers == {"tea": "1"}

    _send_timer_delete_push(sensor, "unrelated")
    assert sensor._deadline_retained_timers == {"tea": "1"}
    _send_timer_delete_push(sensor, "idx-1")
    assert not sensor._deadline_retained_timers
    assert sensor._is_timer_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "1"}
    )
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["pasta"]


def test_delete_push_during_detached_pending_cancels_current_run() -> None:
    """A detached old pending write must not swallow DELETE for the new run."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    pending = sensor.begin_timer_cancellation(sensor._next)
    with patch(
        "custom_components.alexa_media.sensor.async_call_later",
        return_value=MagicMock(),
    ):
        sensor.finish_timer_cancellation(pending, success=None)
    _refresh_timers(sensor, {}, scheduler, version=None)
    _refresh_timers(sensor, {"tea": 30000}, scheduler, version=None)
    assert pending.detached
    assert pending in sensor._pending_timer_cancellations.values()

    _send_timer_delete_push(sensor, "tea")

    assert not sensor._pending_timer_cancellations
    assert not scheduler.pending
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


def test_delete_push_versionless_alias_retired_before_restart() -> None:
    """Confirmed removal forgets all identities of a versionless cancellation."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": None,
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    pending = sensor.begin_timer_cancellation(sensor._next)
    sensor.finish_timer_cancellation(pending, success=True, confirmed_absent=True)

    assert not sensor._cancelled_timer_runs
    assert not sensor._is_timer_cancelled(
        {"notificationIndex": "idx-1", "version": None}
    )
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": None,
                "remainingTime": 30000,
            }
        },
        scheduler,
    )
    assert len(scheduler.pending) == 1


def test_reconcile_matches_alias_when_published_identity_changes() -> None:
    """Reconciliation recognizes a published notification index alias."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    pending = sensor.begin_timer_cancellation(sensor._next)
    scheduler.run_pending()
    with (
        patch("custom_components.alexa_media.sensor.monotonic", return_value=100),
        patch(
            "custom_components.alexa_media.sensor.async_call_later",
            return_value=MagicMock(),
        ),
    ):
        sensor.finish_timer_cancellation(pending, success=None)
    account = {
        "notifications_read_started": 101,
        "notifications": {
            "SERIAL123": {
                "Timer": {
                    "idx-1": {
                        "notificationIndex": "idx-1",
                        "type": "Timer",
                        "status": "ON",
                        "version": "1",
                        "remainingTime": TEA_MS,
                    }
                }
            }
        },
    }
    with patch.object(sensor, "_runtime_data", return_value=account):
        sensor._reconcile_timer_cancellations()

    assert not sensor._pending_timer_cancellations
    assert _fired_timer_ids(sensor) == ["tea"]


def test_delete_marker_blocks_stale_version_and_allows_newer_run() -> None:
    """A stale older snapshot cannot clear a newer DELETE cancellation."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version="2")
    _send_timer_delete_push(sensor, "tea")
    assert ("tea", "2") in sensor._cancelled_timer_runs

    _refresh_timers(sensor, {"tea": TEA_MS - 1000}, scheduler, version="1")
    assert ("tea", "2") in sensor._cancelled_timer_runs
    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"tea": 0}, scheduler, version="1")
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()

    _refresh_timers(sensor, {"tea": 30000}, scheduler, version="3")
    sensor._timestamp += AFTER_DEADLINE
    _refresh_timers(sensor, {"tea": 0}, scheduler, version="3")
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]
    assert not sensor._cancelled_timer_runs


def test_delete_marker_versionless_allows_numeric_successor_only() -> None:
    """Only a valid numeric newer version retires a versionless marker."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_timers(sensor, {"tea": TEA_MS}, scheduler, version=None)
    sensor.mark_timer_cancelled(sensor._next)

    assert sensor._is_timer_cancelled({"id": "tea", "version": "alpha"})
    assert sensor._is_timer_cancelled({"id": "tea", "version": None})
    assert not sensor._is_timer_cancelled({"id": "tea", "version": "2"})
    assert not sensor._cancelled_timer_runs


def test_retiring_delete_marker_updates_alias_running_evidence() -> None:
    """An id-less successor blocks the cancelled run's late completion."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    _send_timer_delete_push(sensor, "idx-1")
    assert sensor._running_timer_runs == {"tea": "1"}

    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "2",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )

    assert not sensor._cancelled_timer_runs
    assert sensor._running_timer_runs == {"tea": "2"}
    _superseded_timers(sensor, {"tea": 0}, version="1")
    assert _fired_timer_ids(sensor) == []

    scheduler.run_pending()
    fired = [
        call.kwargs["event_data"]["event"][1]
        for call in sensor.hass.bus.fire.call_args_list
    ]
    assert [(timer.get("id"), timer.get("version")) for timer in fired] == [(None, "2")]


def test_retiring_delete_marker_keeps_newer_running_version() -> None:
    """Retiring an older marker cannot downgrade newer running evidence."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "5",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "1"}
    )

    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "2",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )

    assert not sensor._cancelled_timer_runs
    assert sensor._running_timer_runs["tea"] == "5"
    _superseded_timers(sensor, {"tea": 0}, version="5")
    assert _fired_timer_ids(sensor) == ["tea"]


def test_delete_marker_keeps_newest_version_across_identity_change() -> None:
    """A delayed DELETE cannot weaken a newer marker across timer identities."""
    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "5"}, "idx-1"
    )
    sensor._all = [
        (
            "idx-1",
            {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "2",
            },
        )
    ]

    _send_timer_delete_push(sensor, "idx-1")

    assert ("tea", "5") in sensor._cancelled_timer_runs
    stale = {"id": "tea", "notificationIndex": "idx-1", "version": "3"}
    assert sensor._is_timer_cancelled(stale, "idx-1")
    assert ("tea", "5") in sensor._cancelled_timer_runs
    assert not sensor._is_timer_cancelled({**stale, "version": "6"}, "idx-1")
    assert not sensor._cancelled_timer_runs


def test_delete_marker_matches_when_id_disappears() -> None:
    """A cancellation marker still matches a record exposing only its index."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    _send_timer_delete_push(sensor, "idx-1")

    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": TEA_MS - 1000,
            }
        },
        scheduler,
    )
    sensor._timestamp += AFTER_DEADLINE
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 0,
            }
        },
        scheduler,
    )
    scheduler.run_pending()

    sensor.hass.bus.fire.assert_not_called()


def test_delete_cancels_unselected_timer_completion() -> None:
    """DELETE marks a timer even when another timer is scheduled next."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": 60000, "pasta": 30000}, scheduler)

    _send_timer_delete_push(sensor, "tea")
    _refresh_timers(sensor, {"tea": 59000, "pasta": 30000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 0}, scheduler)
    scheduler.run_pending()

    assert _fired_timer_ids(sensor) == ["pasta"]


def test_delete_cancels_idless_timer_after_equal_refresh() -> None:
    """DELETE cancels an id-less timer after an unchanged refresh."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    record = {
        "notificationIndex": "idx-1",
        "type": "Timer",
        "status": "ON",
        "version": "1",
        "remainingTime": TEA_MS,
    }
    _refresh_notifications(sensor, {"idx-1": record}, scheduler)
    _refresh_notifications(sensor, {"idx-1": record}, scheduler)

    _send_timer_delete_push(sensor, "idx-1")

    assert not scheduler.pending
    assert ("idx-1", "1") in sensor._cancelled_timer_runs
    scheduler.run_pending()
    sensor.hass.bus.fire.assert_not_called()


def test_delete_markers_and_identities_are_bounded() -> None:
    """Cancellation state stays bounded both per run and across runs."""
    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._cancelled_timer_runs = {
        ("old", str(index)): {"old": None} for index in range(50)
    }
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "notificationIndex": "idx", "version": "1"}, "idx"
    )
    assert len(sensor._cancelled_timer_runs) == 50
    assert ("old", "0") not in sensor._cancelled_timer_runs
    assert ("tea", "1") in sensor._cancelled_timer_runs

    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._cancelled_timer_runs = {
        ("tea", "1"): {
            **{f"old-{index}": None for index in range(200)},
            "tea": None,
        }
    }
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "notificationIndex": "new", "version": "1"}, "new"
    )
    known = sensor._cancelled_timer_runs[("tea", "1")]
    assert len(known) == 200
    assert "old-0" not in known
    assert "new" in known
    assert sensor._is_timer_cancelled(
        {"id": "tea", "notificationIndex": "extra", "version": "1"}, "extra"
    )
    known = sensor._cancelled_timer_runs[("tea", "1")]
    assert len(known) == 200
    assert "extra" in known


def test_delete_markers_merge_when_aliases_meet() -> None:
    """Separate id and index markers merge conservatively when a record has both."""
    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._remember_timer_run_cancelled({"notificationIndex": "idx-1", "version": "4"})
    sensor._remember_timer_run_cancelled({"id": "tea", "version": "5"})

    assert len(sensor._cancelled_timer_runs) == 2
    assert sensor._is_timer_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "3"}, "idx-1"
    )
    assert len(sensor._cancelled_timer_runs) == 1
    assert ("idx-1", "5") in sensor._cancelled_timer_runs


def test_delete_marker_keeps_non_numeric_version_conservative() -> None:
    """Unknown version ordering stays blocked and wins marker merges."""
    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._remember_timer_run_cancelled({"id": "tea", "version": "beta"})
    sensor._remember_timer_run_cancelled({"id": "tea", "version": "2"})

    assert ("tea", "beta") in sensor._cancelled_timer_runs
    assert sensor._is_timer_cancelled({"id": "tea", "version": "2"})
    assert sensor._is_timer_cancelled({"id": "tea", "version": "alpha"})
    assert sensor._is_timer_cancelled({"id": "tea", "version": None})


def test_timer_cancellation_helpers_ignore_timers_without_identity() -> None:
    """Missing timer identities are rejected by cancellation helpers."""
    sensor = _timer_sensor({"tea": TEA_MS})

    assert sensor._remember_timer_run_cancelled({}) is None
    assert sensor._timer_item_key(None) is None
    assert sensor._timer_item_key({"id": "missing"}) is None
    assert sensor._timer_run_keys(None) == []
    assert sensor._timer_run_key(None) == (None, None)
    assert not sensor._timer_runs_overlap(None, None, {}, None)
    assert not sensor._notification_matches("tea", None)
    assert not sensor._is_timer_cancelled(None)
    sensor._type = "Alarm"
    assert not sensor._is_timer_cancelled({"id": "tea", "version": "1"})
    sensor._type = "Timer"
    sensor._remember_timer_run_cancelled({"id": "tea", "version": "1"})
    sensor._forget_timer_run_cancelled({"id": "tea"})
    assert ("tea", "1") in sensor._cancelled_timer_runs
    sensor._cancelled_timer_runs.clear()
    sensor._remember_timer_run_cancelled({"id": "tea", "version": None})
    sensor._forget_timer_run_cancelled({"id": "tea"})
    assert not sensor._cancelled_timer_runs


def test_delete_cancels_retained_timer_without_recorded_identity() -> None:
    """A retained callback falls back to its timer id when no record exists."""
    sensor = _timer_sensor({})
    cancel = MagicMock()
    sensor._expired_trackers["tea"] = cancel
    sensor._expired_timer_versions["tea"] = "1"

    _send_timer_delete_push(sensor, "tea")

    cancel.assert_called_once_with()
    assert "tea" not in sensor._expired_trackers
    assert "tea" not in sensor._expired_timer_versions
    assert "tea" not in sensor._expired_timer_records
    assert sensor._is_timer_cancelled({"id": "tea", "version": "1"})


def test_delete_push_ignores_pending_for_another_notification() -> None:
    """A DELETE for another timer does not resolve an in-flight pending gate."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS}, scheduler)
    pending = sensor.begin_timer_cancellation(sensor._next)

    _send_timer_delete_push(sensor, "other")

    assert sensor._pending_timer_cancellations.get(("tea", "1")) is pending


def test_versionless_retirement_preserves_versioned_delete_marker() -> None:
    """Resolving a versionless delete cannot clear a newer versioned marker."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    sensor._remember_timer_run_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "5"}
    )
    timer = {
        "id": "tea",
        "notificationIndex": "idx-1",
        "type": "Timer",
        "status": "ON",
        "version": None,
        "remainingTime": TEA_MS,
    }
    pending = sensor.begin_timer_cancellation(timer)

    sensor.finish_timer_cancellation(pending, success=True, confirmed_absent=True)

    assert ("tea", "5") in sensor._cancelled_timer_runs
    assert sensor._is_timer_cancelled(
        {"id": "tea", "notificationIndex": "idx-1", "version": "5"}
    )


def test_service_delete_idless_versionless_timer_cancels_and_allows_restart() -> None:
    """A service-style deletion of a key-only timer clears its old callback."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    record = {
        "type": "Timer",
        "status": "ON",
        "version": None,
        "remainingTime": TEA_MS,
    }
    _refresh_notifications(sensor, {"idx-1": record}, scheduler)
    old_callback, deadline = scheduler.pending[0]
    pending = sensor.begin_timer_cancellation(sensor._next.copy())

    sensor.finish_timer_cancellation(pending, success=True, confirmed_absent=True)

    assert sensor._next is None
    assert sensor._next_item_key is None
    assert not sensor._cancelled_timer_runs
    assert not scheduler.pending
    old_callback(deadline)
    sensor.hass.bus.fire.assert_not_called()

    _refresh_notifications(
        sensor, {"idx-1": {**record, "remainingTime": 30000}}, scheduler
    )
    scheduler.run_pending()

    assert sensor.hass.bus.fire.call_count == 1


@pytest.mark.parametrize("active_stale_record", [False, True])
def test_delete_push_preserves_protected_finished_timer_completion(
    active_stale_record,
) -> None:
    """DELETE does not cancel a completion protected by finished-timer cleanup."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({"tea": TEA_MS, "pasta": 60000}, scheduler)
    _refresh_timers(sensor, {"tea": 0, "pasta": 16000}, scheduler)
    finished = sensor._timer_at_zero("tea")
    assert sensor.begin_timer_cancellation(finished) is None
    assert "tea" in sensor._cleanup_retained_timers

    _refresh_timers(sensor, {"pasta": 16000}, scheduler)
    assert "tea" in sensor._expired_trackers
    if active_stale_record:
        sensor._all = [
            (
                "tea",
                {
                    "id": "tea",
                    "type": "Timer",
                    "status": "ON",
                    "version": "1",
                    "remainingTime": 1000,
                },
            )
        ]

    _send_timer_delete_push(sensor, "tea")

    assert "tea" in sensor._expired_trackers
    assert not sensor._is_timer_cancelled({"id": "tea", "version": "1"})
    scheduler.run_pending()
    assert sorted(_fired_timer_ids(sensor)) == ["pasta", "tea"]


def test_delete_push_cancels_retained_timer_with_active_alias() -> None:
    """DELETE cancels an older retained callback even if a stale alias matched."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "id": "tea",
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": None,
                "remainingTime": TEA_MS,
            }
        },
        scheduler,
    )
    sensor._timestamp += AFTER_DEADLINE
    _refresh_notifications(sensor, {}, scheduler)
    assert "tea" in sensor._deadline_retained_timers
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": None,
                "remainingTime": 1000,
            }
        },
        scheduler,
    )
    assert "tea" in sensor._expired_trackers

    _send_timer_delete_push(sensor, "idx-1")
    _refresh_notifications(sensor, {}, scheduler)
    scheduler.run_pending()

    assert not sensor._expired_trackers
    sensor.hass.bus.fire.assert_not_called()


def test_delete_push_preserves_cleanup_completion_for_idless_alias() -> None:
    """An id-less stale alias cannot cancel a cleanup-protected completion."""
    scheduler = _FakeScheduler()
    sensor = _timer_sensor({}, scheduler)
    record = {
        "id": "tea",
        "notificationIndex": "idx-1",
        "type": "Timer",
        "status": "ON",
        "version": "1",
        "remainingTime": TEA_MS,
    }
    _refresh_notifications(sensor, {"idx-1": record}, scheduler)
    _refresh_notifications(sensor, {"idx-1": {**record, "remainingTime": 0}}, scheduler)
    finished = sensor._timer_at_zero("tea")
    assert sensor.begin_timer_cancellation(finished) is None
    assert "tea" in sensor._cleanup_retained_timers
    _refresh_notifications(sensor, {}, scheduler)
    assert "tea" in sensor._expired_trackers
    _refresh_notifications(
        sensor,
        {
            "idx-1": {
                "notificationIndex": "idx-1",
                "type": "Timer",
                "status": "ON",
                "version": "1",
                "remainingTime": 1000,
            }
        },
        scheduler,
    )
    assert scheduler.pending

    _send_timer_delete_push(sensor, "idx-1")

    assert "tea" in sensor._expired_trackers
    assert not sensor._cancelled_timer_runs
    scheduler.run_pending()
    assert _fired_timer_ids(sensor) == ["tea"]


def test_cleanup_protection_helper_checks_identities_and_versions() -> None:
    """Cleanup protection distinguishes versions and stored retained aliases."""
    sensor = _timer_sensor({"tea": TEA_MS})
    sensor._cleanup_retained_timers = {"tea"}
    sensor._expired_timer_versions = {"tea": "1"}
    sensor._expired_timer_records = {
        "tea": ("idx-1", {"id": "tea", "notificationIndex": "idx-1", "version": "1"})
    }

    assert not sensor._is_cleanup_protected_timer({}, None)
    assert not sensor._is_cleanup_protected_timer({"id": "tea", "version": "2"})
    assert sensor._is_cleanup_protected_timer(
        {"notificationIndex": "idx-1", "version": "1"}
    )
    sensor._expired_timer_records.clear()
    assert not sensor._is_cleanup_protected_timer(
        {"notificationIndex": "idx-1", "version": "1"}
    )
