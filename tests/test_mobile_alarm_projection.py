"""Regression tests for mobile alarm projection."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from custom_components.alexa_media import mobile_app as mobile

ANDROID = mobile.ANDROID_TYPE
devices = {
    "phone": {mobile.MOBILE_APP: True, "deviceType": ANDROID},
    "registration": {"deviceType": mobile.REGISTRATION_TYPE},
}


def alarm(status="ON", **kw):
    return {
        "alarmToken": "alarm-1",
        "endpointIds": [f"phone@{ANDROID}"],
        "status": status,
        "trigger": {
            "scheduledTime": "2026-12-23T18:00:00",
            "timeZoneId": "America/Vancouver",
        },
        "updatedTime": "2026-12-23T07:46:18.592Z",
        **kw,
    }


class AlarmProjectionTests(unittest.TestCase):
    def test_states_and_timezone(self):
        for status in ("ON", "OFF", "ON"):
            with patch.object(
                mobile, "ZoneInfo", return_value=timezone(timedelta(hours=-7))
            ) as zone:
                result = mobile.mobile_alarm_rows([alarm(status)], devices)
                zone.assert_called_once_with("America/Vancouver")
            self.assertEqual(len(result), 1)
            row = result[0]
            self.assertEqual(row["status"], status)
            self.assertEqual(row["deviceSerialNumber"], "phone")
            self.assertEqual(row["notificationIndex"], "alarm-1")
            self.assertIsNone(row["version"])
            self.assertEqual(row["date_time"], "2026-12-23T18:00:00-07:00")
            self.assertEqual(
                row["lastUpdatedDate"],
                int(
                    datetime.fromisoformat("2026-12-23T07:46:18.592Z").timestamp()
                    * 1000
                ),
            )

    def test_exact_identity(self):
        self.assertEqual(
            mobile.mobile_alarm_rows(
                [
                    alarm(
                        endpointIds=[
                            "phone@other",
                            "registration@" + mobile.REGISTRATION_TYPE,
                        ]
                    )
                ],
                devices,
            ),
            [],
        )

    def test_missing_or_malformed(self):
        self.assertIsNone(mobile.mobile_alarm_rows(None, devices))
        self.assertIsNone(mobile.mobile_alarm_rows([alarm(trigger={})], devices))
        self.assertIsNone(mobile.mobile_alarm_rows([alarm(), alarm()], devices))
        self.assertEqual(mobile.mobile_alarm_rows([], devices), [])

    def test_merge(self):
        with patch.object(
            mobile, "ZoneInfo", return_value=timezone(timedelta(hours=-7))
        ):
            row = mobile.mobile_alarm_rows([alarm()], devices)[0]
        task = {"type": "Task"}
        echo = {
            "type": "Alarm",
            "deviceSerialNumber": "echo",
            "deviceType": "other",
            "notificationIndex": "alarm-1",
        }
        self.assertEqual(
            mobile.merge_mobile_alarm_rows([task, echo], [row]), [task, echo, row]
        )
        self.assertEqual(mobile.merge_mobile_alarm_rows([row], [row]), [row])
