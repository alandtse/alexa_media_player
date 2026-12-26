"""Regression tests for mobile timer projection and persisted identities."""

from datetime import datetime, timedelta, timezone
import unittest

from custom_components.alexa_media import mobile_app as mobile

TIMER_ID = "12345678-1234-1234-1234-123456789abc_TIMER"
SERIAL = "phone"
KEY = (SERIAL, TIMER_ID)
DEVICES = {SERIAL: {mobile.MOBILE_APP: True, "deviceType": mobile.ANDROID_TYPE}}
NOW = datetime(2026, 12, 23, 9, 8, tzinfo=timezone.utc)


def timer(token=TIMER_ID, status="ON", seconds=600):
    return {
        "id": token,
        "status": status,
        "duration": "PT10M",
        "triggerTime": (NOW + timedelta(seconds=seconds)).isoformat(),
    }


class ProjectionTests(unittest.TestCase):
    def test_identity(self):
        payload = {
            "dopplerId": {
                "deviceSerialNumber": SERIAL,
                "deviceType": mobile.ANDROID_TYPE,
            },
            "notificationId": TIMER_ID,
        }
        self.assertEqual(mobile.mobile_timer_identity(payload, DEVICES), KEY)
        self.assertIsNone(mobile.mobile_timer_identity(payload, {}))
        for value in (
            None,
            "abc_TIMER",
            TIMER_ID[:-6],
            TIMER_ID.replace("_TIMER", "_REMINDER"),
        ):
            self.assertIsNone(
                mobile.mobile_timer_identity(
                    {**payload, "notificationId": value}, DEVICES
                )
            )
        self.assertIsNone(
            mobile.mobile_timer_identity(
                {
                    **payload,
                    "dopplerId": {"deviceSerialNumber": SERIAL, "deviceType": "wrong"},
                },
                DEVICES,
            )
        )

    def test_absolute_deadline_and_expiry(self):
        row = mobile.mobile_timer_row(SERIAL, TIMER_ID, timer())
        self.assertIsNone(row["version"])
        self.assertEqual(row["triggerTime"], (NOW + timedelta(minutes=10)).isoformat())
        cached = {KEY: row}
        self.assertEqual(
            mobile.merge_mobile_timer_rows([], cached, NOW)[0]["remainingTime"], 600000
        )
        self.assertEqual(
            mobile.merge_mobile_timer_rows([], cached, NOW + timedelta(minutes=3))[0][
                "remainingTime"
            ],
            420000,
        )
        self.assertEqual(
            mobile.merge_mobile_timer_rows([], cached, NOW + timedelta(minutes=10)), []
        )
        self.assertEqual(row["remainingTime"], 0)

    def test_multiple_and_terminal(self):
        second = TIMER_ID.replace("12345678", "87654321")
        cached = {
            KEY: mobile.mobile_timer_row(SERIAL, TIMER_ID, timer()),
            (SERIAL, second): mobile.mobile_timer_row(
                SERIAL, second, timer(second, seconds=60)
            ),
        }
        self.assertEqual(
            sorted(
                r["remainingTime"]
                for r in mobile.merge_mobile_timer_rows([], cached, NOW)
            ),
            [60000, 600000],
        )
        cached[KEY] = mobile.mobile_timer_row(
            SERIAL, TIMER_ID, {"id": TIMER_ID, "status": "OFF"}
        )
        self.assertEqual(len(mobile.merge_mobile_timer_rows([], cached, NOW)), 1)

    def test_invalid(self):
        self.assertIsNone(mobile.mobile_timer_row(SERIAL, TIMER_ID, timer("wrong")))
        self.assertIsNone(
            mobile.mobile_timer_row(
                SERIAL,
                TIMER_ID,
                {"id": TIMER_ID, "status": "ON", "triggerTime": "2026-12-23T09:18:00"},
            )
        )
        self.assertIsNone(
            mobile.mobile_timer_row(
                SERIAL, TIMER_ID, {"id": TIMER_ID, "status": "PAUSED"}
            )
        )


class PersistenceTests(unittest.TestCase):
    def test_roundtrip_and_expired_filter(self):
        deadline = (NOW + timedelta(minutes=10)).isoformat()
        data = mobile.serialize_mobile_timer_ids({KEY: deadline})
        self.assertEqual(mobile.restore_mobile_timer_ids(data, NOW), {KEY: deadline})
        self.assertEqual(
            mobile.restore_mobile_timer_ids(data, NOW + timedelta(minutes=11)), {}
        )
        data["timers"].extend(
            [
                {"serial": "phone", "id": "../x_TIMER", "trigger_time": deadline},
                {"serial": "phone", "id": TIMER_ID, "trigger_time": "bad"},
            ]
        )
        self.assertEqual(mobile.restore_mobile_timer_ids(data, NOW), {KEY: deadline})
        self.assertEqual(set(data["timers"][0]), {"serial", "id", "trigger_time"})
