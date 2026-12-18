"""Tests for sensor module.

Tests the sensor functionality using pytest-homeassistant-custom-component.
"""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.sensor import (
    AlarmSensor,
    AlexaMediaNotificationSensor,
    TemperatureSensor,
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
    event = sensor.hass.bus.async_fire.call_args.kwargs["event_data"]["event"]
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


@pytest.mark.parametrize("initial", ["42", 0])
def test_dismissal_after_immediate_off(initial):
    """Keep dismissal tracking while no alarm is active."""
    client = SimpleNamespace(
        unique_id="SERIAL123", device_serial_number="SERIAL123", assumed_state=False
    )
    sensor = AlarmSensor(client, {}, "test@example.com")
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.echo_next_alarm"
    now = datetime.datetime(2026, 12, 14, 8, 0, tzinfo=datetime.UTC)
    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch("custom_components.alexa_media.sensor.async_track_point_in_utc_time"),
    ):
        for status, version in [
            ("ON", initial),
            ("OFF", initial),
            ("OFF", int(initial) - 1),
            ("OFF", int(initial) + 1),
        ]:
            sensor._n_dict = {
                "a": {
                    "id": "a",
                    "type": "Alarm",
                    "status": status,
                    "version": version,
                    "date_time": now + datetime.timedelta(hours=1),
                }
            }
            sensor._n_dict["bad"] = {**sensor._n_dict["a"], "id": [], "status": "OFF"}
            sensor._process_raw_notifications()
            if status == "OFF":
                assert sensor._next is None
            if version != int(initial) + 1:
                assert sensor._dismissed is None
        assert sensor._dismissed == now.isoformat()


def test_dismissal_after_immediate_off_signal():
    client = SimpleNamespace(
        unique_id="SERIAL123", device_serial_number="SERIAL123", assumed_state=False
    )
    sensor = AlarmSensor(client, {}, "test@example.com")
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.echo_next_alarm"
    sensor._pending_dismissals["a"] = ("ON", "42")
    with patch.object(sensor, "schedule_update_ha_state") as notify:
        sensor._handle_event({"alarm_dismissed": ("other", "a")})
        assert sensor._dismissed is None
        sensor._handle_event({"alarm_dismissed": ("SERIAL123", "a")})
        assert sensor._dismissed is not None
        assert "a" not in sensor._pending_dismissals
        notify.assert_called_once()
