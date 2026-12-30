"""Regression tests for independently addressable Android Alexa endpoints."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import pytest

from custom_components.alexa_media import media_player, mobile_app as mobile
from custom_components.alexa_media.media_player import AlexaClient

SERIAL = "phone1234"
UUID = "registration1234"
TRACK = "spotify:track:example"


def parent():
    return {
        "serialNumber": UUID,
        "deviceType": mobile.REGISTRATION_TYPE,
        "accountName": "This Device",
        "capabilities": ["TIMERS_AND_ALARMS", "REMINDERS"],
        "online": True,
        "appDeviceList": [
            {
                "serialNumber": SERIAL,
                "deviceType": mobile.ANDROID_TYPE,
                "deviceAccountId": "child",
            },
            {"serialNumber": "other", "deviceType": "other"},
        ],
    }


def row(**kwargs):
    return {"deviceSerialNumber": SERIAL, "deviceType": mobile.ANDROID_TYPE, **kwargs}


class DiscoveryTests(unittest.TestCase):
    def test_promotes_without_mutating_or_inheriting(self):
        original = [parent()]
        before = deepcopy(original)
        result = mobile.expand_mobile_apps(
            original,
            UUID,
            [row(softwareVersion="130050002")],
            [row(ascendingAlarmEnabled=False)],
            {},
        )
        self.assertEqual(original, before)
        registration, phone = result
        self.assertEqual(registration["appDeviceList"], [parent()["appDeviceList"][1]])
        self.assertEqual(phone["serialNumber"], SERIAL)
        self.assertEqual(phone["deviceAccountId"], "child")
        self.assertEqual(phone["accountName"], "Alexa Mobile (Android) 1234")
        self.assertIsNone(phone["online"])
        self.assertFalse(phone["ascending_alarm"])
        self.assertEqual(
            set(phone["capabilities"]),
            {"MUSIC_SKILL", "CUSTOM_ALARM_TONE", "ASCENDING_ALARM_VOLUME", "REMINDERS"},
        )
        self.assertEqual(phone["softwareVersion"], "130050002")
        self.assertNotIn("TIMERS_AND_ALARMS", phone["capabilities"])
        self.assertIn("REMINDERS", phone["capabilities"])

    def test_generic_mobile_names_are_distinguished(self):
        data = parent()
        data["appDeviceList"][0]["accountName"] = "This mobile device"
        data["appDeviceList"] += [
            {
                "serialNumber": "phone5678",
                "deviceType": mobile.ANDROID_TYPE,
                "accountName": "  THIS DEVICE  ",
            },
            {
                "serialNumber": "phone9012",
                "deviceType": mobile.ANDROID_TYPE,
                "accountName": "Daniel's phone",
            },
        ]
        result = mobile.expand_mobile_apps([data], UUID, [], [], {})
        self.assertEqual(
            [item["accountName"] for item in result[1:]],
            [
                "Alexa Mobile (Android) 1234",
                "Alexa Mobile (Android) 5678",
                "Daniel's phone",
            ],
        )

    def test_other_registration_unchanged(self):
        data = [parent()]
        self.assertEqual(mobile.expand_mobile_apps(data, "else", [], [], {}), data)

    def test_existing_top_level_authoritative(self):
        data = [parent(), {"serialNumber": SERIAL, "accountName": "actual"}]
        result = mobile.expand_mobile_apps(data, UUID, [], [], {})
        self.assertEqual(len(result), 2)
        self.assertEqual(result[-1], data[-1])
        self.assertEqual(result[0]["appDeviceList"], [parent()["appDeviceList"][1]])

    def test_partial_response_retains_confirmed_config(self):
        last = {SERIAL: {"ascending_alarm": False, "softwareVersion": "123"}}
        result = mobile.expand_mobile_apps([parent()], UUID, {}, None, last)[-1]
        self.assertFalse(result["ascending_alarm"])
        self.assertEqual(result["softwareVersion"], "123")

    def test_wrong_type_and_malformed_children(self):
        data = parent()
        data["appDeviceList"] += [
            None,
            {},
            {"serialNumber": SERIAL, "deviceType": mobile.ANDROID_TYPE},
        ]
        result = mobile.expand_mobile_apps(
            [data],
            UUID,
            [],
            [
                {
                    "deviceSerialNumber": SERIAL,
                    "deviceType": "wrong",
                    "ascendingAlarmEnabled": True,
                }
            ],
            {},
        )
        self.assertEqual(len(result), 2)
        self.assertNotIn("ascending_alarm", result[-1])


def audio(state="PLAYING", serial=SERIAL, device_type=mobile.ANDROID_TYPE):
    return {
        "dopplerId": {"deviceSerialNumber": serial, "deviceType": device_type},
        "audioPlayerState": state,
        "mediaReferenceId": "EMP_ALEXA-session:" + TRACK,
    }


def metadata(track=TRACK, session="one"):
    return {
        "update": {
            "taskSessionId": session,
            "update": {
                "nowPlayingData": {
                    "mediaId": track,
                    "infoText": {"title": "Track"},
                    "progress": {"mediaLength": 180000, "mediaProgress": 30000},
                    "mainArt": {"fullUrl": "content://phone/art"},
                    "volume": {"volume": 65},
                }
            },
        }
    }


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.player = mobile.MobilePlayback()

    def test_exact_device_and_track(self):
        self.assertFalse(self.player.observe_audio(audio(serial="wrong"), SERIAL))
        self.assertFalse(self.player.observe_audio(audio(device_type="wrong"), SERIAL))
        self.assertTrue(self.player.observe_audio(audio(), SERIAL))
        self.assertFalse(self.player.observe_metadata(metadata(TRACK + "suffix")))
        data = metadata()
        before = deepcopy(data)
        self.assertTrue(self.player.observe_metadata(data))
        self.assertEqual(data, before)
        self.assertEqual(self.player.metadata["progress"]["mediaLength"], 180)
        self.assertEqual(self.player.metadata["progress"]["mediaProgress"], 30)
        self.assertIsNone(self.player.metadata["mainArt"]["url"])
        self.assertIsNone(self.player.metadata["volume"])

    def test_live_emp_reference_variant(self):
        data = audio()
        data["mediaReferenceId"] = "EMP_e4000730-0b54-4356-b8e4-39596607b0ab:" + TRACK
        self.assertTrue(self.player.observe_audio(data, SERIAL))
        self.assertFalse(self.player.observe_metadata(metadata(TRACK + "suffix")))
        self.assertTrue(self.player.observe_metadata(metadata()))
        self.assertEqual(self.player.metadata["infoText"]["title"], "Track")

    def test_reference_without_media_id_or_session(self):
        for reference in (
            "EMP_abc:",
            "EMP_:" + TRACK,
            "OTHER_abc:" + TRACK,
            TRACK,
            None,
        ):
            with self.subTest(reference=reference):
                self.assertIsNone(mobile.media_id_from_reference(reference))

    def test_spotify_android_artwork(self):
        image_id = "ab67616d0000b27320d67badbf5b3615d986d769"
        data = metadata()
        art = data["update"]["update"]["nowPlayingData"]["mainArt"]
        art["fullUrl"] = (
            "content://com.spotify.mobile.android.mediaapi/"
            f"spotify%3Aimage%3A{image_id}?transformation=NONE"
        )
        self.player.observe_audio(audio(), SERIAL)
        self.assertTrue(self.player.observe_metadata(data))
        self.assertEqual(
            self.player.metadata["mainArt"]["url"],
            f"https://i.scdn.co/image/{image_id}",
        )
        self.assertNotIn("url", art)

    def test_artwork_prefers_public_url_and_rejects_unrecognized_content(self):
        image_id = "ab67616d0000b27320d67badbf5b3615d986d769"
        for url in (
            f"content://other.provider/spotify%3Aimage%3A{image_id}",
            "content://com.spotify.mobile.android.mediaapi/spotify%3Aimage%3Ashort",
            f"content://com.spotify.mobile.android.mediaapi/spotify%3Aimage%3A{image_id}/extra",
        ):
            with self.subTest(url=url):
                self.assertIsNone(mobile.artwork_url({"fullUrl": url}))
        self.assertEqual(
            mobile.artwork_url(
                {"url": "content://phone/art", "fullUrl": "https://example.com/art"}
            ),
            "https://example.com/art",
        )

    def test_ambiguous_and_other_session_ignored(self):
        self.player.observe_audio(audio(), SERIAL)
        self.assertFalse(self.player.observe_metadata(metadata(), ambiguous=True))
        self.assertTrue(self.player.observe_metadata(metadata()))
        self.assertFalse(self.player.observe_metadata(metadata(session="two")))

    def test_pause_and_finish(self):
        self.player.observe_audio(audio(), SERIAL)
        self.player.observe_metadata(metadata())
        self.assertFalse(self.player.observe_audio(audio(), SERIAL))
        self.assertTrue(self.player.observe_audio(audio("PAUSED"), SERIAL))
        self.assertIsNotNone(self.player.metadata)
        self.assertTrue(self.player.observe_audio(audio("FINISHED"), SERIAL))
        self.assertEqual(self.player.state, "IDLE")
        self.assertIsNone(self.player.metadata)
        self.assertFalse(self.player.observe_metadata(metadata()))
        self.assertTrue(self.player.observe_audio(audio(), SERIAL))
        self.assertTrue(self.player.observe_metadata(metadata(session="two")))

    def test_malformed_inputs(self):
        self.assertFalse(self.player.observe_audio(None, SERIAL))
        self.player.observe_audio(audio(), SERIAL)
        self.assertFalse(self.player.observe_metadata({"update": []}))
        data = metadata()
        data["update"]["update"]["nowPlayingData"]["progress"]["mediaProgress"] = float(
            "inf"
        )
        self.assertTrue(self.player.observe_metadata(data))
        self.assertIsNone(self.player.metadata["progress"]["mediaProgress"])
        self.assertIsNone(self.player.position_updated_at)
        self.player.observe_audio(audio("PAUSED"), SERIAL)
        self.assertIsNone(self.player.position_updated_at)


@pytest.mark.parametrize(
    "other_refs",
    [
        {"_session": {"mediaId": TRACK}},
        {"_waiting_media_id": "EMP_ALEXA-other:" + TRACK},
        {"_mobile_playback": SimpleNamespace(reference="EMP_ALEXA-other:" + TRACK)},
    ],
)
def test_entity_mobile_playback(monkeypatch, other_refs):
    """Apply real mobile push handling without advertising unverified controls."""
    clock = SimpleNamespace(now=datetime(2026, 12, 23, tzinfo=timezone.utc))
    monkeypatch.setattr(media_player.util, "utcnow", lambda: clock.now)
    player = SimpleNamespace(
        _mobile_playback=mobile.MobilePlayback(),
        device_serial_number=SERIAL,
        _device_type=mobile.ANDROID_TYPE,
        _account_record=Mock(
            return_value={
                "entities": {"media_player": {}},
                "config_entry": SimpleNamespace(entry_id="entry"),
            }
        ),
        _clear_media_details=Mock(),
        _set_attrs=Mock(),
        schedule_update_ha_state=Mock(),
    )

    def handle(event):
        AlexaClient._handle_mobile_media(player, {"source_entry_id": "entry", **event})

    handle({"player_state": None})
    handle({"now_playing": metadata()})
    player.schedule_update_ha_state.assert_not_called()
    handle(
        {
            "player_state": {
                "dopplerId": audio()["dopplerId"],
                "dopplerConnectionState": "OFFLINE",
            }
        }
    )
    assert not player._available
    assert player._mobile_connected is False
    handle({"player_state": audio()})
    assert player._available
    assert player._mobile_connected is True
    assert player._media_player_state == "PLAYING"
    assert player._media_vol_level is None
    assert not player._attr_supported_features
    other = SimpleNamespace(state="playing", **other_refs)
    player._account_record.return_value["entities"]["media_player"]["else"] = other
    handle({"now_playing": metadata()})
    player._set_attrs.assert_not_called()
    other.state = "paused"
    handle({"now_playing": metadata()})
    player._set_attrs.assert_not_called()
    other.state = "idle"
    handle({"now_playing": metadata(), "source_entry_id": "other"})
    player._set_attrs.assert_not_called()
    handle({"now_playing": metadata()})
    assert player._session["infoText"]["title"] == "Track"
    observed_at = player._player_info["last_update"]
    clock.now += timedelta(seconds=12)
    handle({"player_state": audio("PAUSED")})
    assert player._player_info["last_update"] == clock.now
    assert player._session["progress"]["mediaProgress"] == 42
    assert player._mobile_playback.progress_observed_at == observed_at
    assert player._mobile_playback.metadata["progress"]["mediaProgress"] == 30
    paused_at = clock.now
    clock.now += timedelta(seconds=60)
    handle(
        {
            "player_state": {
                "dopplerId": audio()["dopplerId"],
                "dopplerConnectionState": "OFFLINE",
            }
        }
    )
    assert not player._available
    handle({"player_state": audio("PAUSED", serial="wrong")})
    assert not player._available
    assert player._mobile_connected is False
    handle({"player_state": audio("PAUSED")})
    assert player._available
    assert player._mobile_connected is True
    assert player._player_info["last_update"] == paused_at
    handle({"player_state": audio()})
    assert player._player_info["last_update"] == clock.now
    assert player._session["progress"]["mediaProgress"] == 42
    clock.now += timedelta(seconds=999)
    handle({"player_state": audio("PAUSED")})
    assert player._session["progress"]["mediaProgress"] == 180
    handle({"player_state": audio("FINISHED")})
    assert player._media_player_state == "IDLE"
    assert player._session is None
    assert player._mobile_playback.position_updated_at is None


if __name__ == "__main__":
    unittest.main(verbosity=2)
