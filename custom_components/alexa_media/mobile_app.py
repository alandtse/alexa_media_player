"""Normalize independently addressable Alexa Android application endpoints."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
import re
from urllib.parse import unquote, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ANDROID_TYPE = "A2TF17PFR55MTB"
REGISTRATION_TYPE = "A2IVLV5VM2W81"
MOBILE_APP = "_mobile_app"


def _matching_row(rows, serial):
    return next(
        (
            row
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict)
            and row.get("deviceSerialNumber") == serial
            and row.get("deviceType") == ANDROID_TYPE
        ),
        {},
    )


def expand_mobile_apps(devices, uuid, notification_states, ascending_states, previous):
    """Promote Android children of this login's registration, without aliasing.

    Names and capabilities are not inherited from the emulated iOS parent.
    The registration is not an observation of the phone's connectivity.
    """
    if not isinstance(devices, list) or not isinstance(uuid, str):
        return devices
    top_level = {
        device.get("serialNumber")
        for device in devices
        if isinstance(device, dict) and isinstance(device.get("serialNumber"), str)
    }
    promoted = {}
    result = []
    for device in devices:
        if (
            not isinstance(device, dict)
            or device.get("deviceType") != REGISTRATION_TYPE
            or str(device.get("serialNumber", "")).casefold() != uuid.casefold()
            or not isinstance(device.get("appDeviceList"), list)
        ):
            result.append(device)
            continue
        aliases = []
        for app in device["appDeviceList"]:
            if (
                not isinstance(app, dict)
                or not isinstance(app.get("serialNumber"), str)
                or not app["serialNumber"]
            ):
                continue
            if (
                app.get("deviceType") != ANDROID_TYPE
                or (serial := app["serialNumber"]).casefold() == uuid.casefold()
            ):
                aliases.append(app)
                continue
            # An independently listed device already has authoritative metadata.
            if serial in top_level or serial in promoted:
                continue
            last = previous.get(serial, {})
            volume = _matching_row(notification_states, serial)
            ascending = _matching_row(ascending_states, serial)
            capabilities = ["MUSIC_SKILL", "CUSTOM_ALARM_TONE", "REMINDERS"]
            ascending_value = ascending.get("ascendingAlarmEnabled")
            if not isinstance(ascending_value, bool):
                ascending_value = last.get("ascending_alarm")
            if isinstance(ascending_value, bool):
                capabilities.append("ASCENDING_ALARM_VOLUME")
            # Reminders are confirmed via legacy notifications; alarms use a
            # separate source. Timers use individual push-triggered reads.
            name = app.get("accountName")
            if not isinstance(name, str) or name.strip().casefold() in (
                "",
                "this device",
                "this mobile device",
                "alexa on this phone",
            ):
                name = f"Alexa Mobile (Android) {serial[-4:]}"
            software = volume.get("softwareVersion")
            if not isinstance(software, str) or not software:
                software = last.get("softwareVersion")
            promoted[serial] = {
                MOBILE_APP: True,
                "accountName": name,
                "serialNumber": serial,
                "deviceType": ANDROID_TYPE,
                "deviceTypeFriendlyName": "Alexa Mobile Voice Android",
                "deviceFamily": "VOX",
                "deviceAccountId": app.get("deviceAccountId"),
                "deviceOwnerCustomerId": app.get("deviceOwnerCustomerId"),
                "softwareVersion": software,
                "online": None,
                "capabilities": capabilities,
                "appDeviceList": [],
                "clusterMembers": [],
                "parentClusters": [],
            }
            if isinstance(ascending_value, bool):
                promoted[serial]["ascending_alarm"] = ascending_value
        result.append({**device, "appDeviceList": aliases})
    return [*result, *promoted.values()]


def media_id_from_reference(reference):
    """Extract an exact media ID from an observed EMP reference."""
    if not isinstance(reference, str) or not reference:
        return None
    # Both EMP_ALEXA-<session>:<mediaId> and EMP_<session>:<mediaId>
    # have been observed for the same Android endpoint.
    prefix, separator, media_id = reference.partition(":")
    if separator and prefix.startswith("EMP_") and len(prefix) > len("EMP_"):
        return media_id or None
    return None


def artwork_url(art):
    """Resolve only observed Spotify Android image references to public artwork."""
    for key in ("url", "fullUrl"):
        url = art.get(key)
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    for key in ("url", "fullUrl"):
        url = art.get(key)
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (
            parsed.scheme != "content"
            or parsed.netloc != "com.spotify.mobile.android.mediaapi"
        ):
            continue
        match = re.fullmatch(r"/spotify:image:([0-9a-f]{40})", unquote(parsed.path))
        if match:
            # Echo metadata supplied this same image ID on Spotify's HTTPS CDN.
            return f"https://i.scdn.co/image/{match.group(1)}"
    return None


@dataclass
class MobilePlayback:
    """Push-only media observations for one registration."""

    state: str | None = None
    reference: str | None = None
    session_id: str | None = None
    metadata: dict | None = None
    progress_observed_at: datetime | None = None
    position_updated_at: datetime | None = None
    position: float | None = None

    def observe_audio(self, payload, serial, *, now=None):
        """Return None for rejected events, otherwise whether playback changed."""
        if not isinstance(payload, dict) or payload.get("error") is True:
            return None
        identity = payload.get("dopplerId")
        if not isinstance(identity, dict) or (
            identity.get("deviceSerialNumber") != serial
            or identity.get("deviceType") != ANDROID_TYPE
        ):
            return None
        state = payload.get("audioPlayerState")
        if state in ("FINISHED", "INTERRUPTED", "STOPPED", "IDLE"):
            state = "IDLE"
            reference = None
        elif state in ("PLAYING", "PAUSED"):
            reference = payload.get("mediaReferenceId")
            if not isinstance(reference, str):
                reference = self.reference
        else:
            return None
        if reference != self.reference or state == "IDLE":
            self.metadata = None
            self.session_id = None
            self.progress_observed_at = None
            self.position_updated_at = None
            self.position = None
        elif state != self.state and self.position_updated_at is not None:
            # Rebase only on a real state transition; do not relabel old
            # progress as a new observation or count time spent paused.
            now = now or datetime.now(timezone.utc)
            if self.state == "PLAYING":
                self.position += max(
                    0, (now - self.position_updated_at).total_seconds()
                )
                duration = self.metadata["progress"]["mediaLength"]
                if duration is not None:
                    self.position = min(self.position, duration)
            self.position_updated_at = now
        changed = state != self.state or reference != self.reference
        self.state = state
        self.reference = reference
        return changed

    def observe_metadata(self, payload, *, ambiguous=False, now=None):
        """Correlate account-wide metadata conservatively to a current track."""
        if (
            ambiguous
            or not isinstance(payload, dict)
            or self.state
            not in (
                "PLAYING",
                "PAUSED",
            )
        ):
            return False
        outer = payload.get("update")
        if not isinstance(outer, dict):
            return False
        update = outer.get("update")
        if not isinstance(update, dict):
            return False
        info = update.get("nowPlayingData")
        session_id = outer.get("taskSessionId")
        if (
            not isinstance(info, dict)
            or not isinstance(session_id, str)
            or not session_id
            or not (media_id := media_id_from_reference(self.reference))
            or info.get("mediaId") != media_id
            or (self.session_id and self.session_id != session_id)
        ):
            return False
        # Media ID is a correlation hint, not an identity. Require an exact
        # match without competing active players and pin the session thereafter.
        self.session_id = session_id
        data = deepcopy(info)
        data["state"] = self.state
        progress = data.get("progress")
        if isinstance(progress, dict):
            for key in ("mediaLength", "mediaProgress"):
                value = progress.get(key)
                progress[key] = (
                    int(value / 1000)
                    if type(value) in (int, float) and isfinite(value) and value >= 0
                    else None
                )
        art = data.get("mainArt")
        if isinstance(art, dict):
            art["url"] = artwork_url(art)
        data["volume"] = None
        data["lemurVolume"] = None
        self.metadata = data
        self.position = (
            progress.get("mediaProgress") if isinstance(progress, dict) else None
        )
        self.progress_observed_at = self.position_updated_at = (
            (now or datetime.now(timezone.utc)) if self.position is not None else None
        )
        return True


MOBILE_ALARM_SOURCE = "_mobile_alarm_v1"


def mobile_alarm_rows(alarms, devices):
    """Project verified Android alarms into AMP's existing notification schema.

    Scope by both serial and device type; never fabricate legacy versions.
    None means incomplete or malformed data, while [] means no mobile alarms.
    """
    if not isinstance(alarms, list):
        return None
    endpoints = {
        f"{serial}@{device['deviceType']}": serial
        for serial, device in devices.items()
        if device.get(MOBILE_APP) and device.get("deviceType") == ANDROID_TYPE
    }
    result = {}
    for alarm in alarms:
        if not isinstance(alarm, dict):
            return None
        endpoint_ids = alarm.get("endpointIds")
        if not isinstance(endpoint_ids, list) or any(
            not isinstance(endpoint, str) for endpoint in endpoint_ids
        ):
            return None
        matched = endpoints.keys() & set(endpoint_ids)
        if not matched:
            continue
        token = alarm.get("alarmToken")
        status = alarm.get("status")
        trigger = alarm.get("trigger")
        if (
            not isinstance(token, str)
            or not token
            or not isinstance(status, str)
            or not status
            or not isinstance(trigger, dict)
        ):
            return None
        try:
            scheduled = datetime.fromisoformat(trigger["scheduledTime"])
            zone = ZoneInfo(trigger["timeZoneId"])
            scheduled = (
                scheduled.replace(tzinfo=zone)
                if scheduled.tzinfo is None
                else scheduled.astimezone(zone)
            )
        except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError):
            return None
        row = {
            MOBILE_ALARM_SOURCE: True,
            "type": "Alarm",
            "status": status,
            "notificationIndex": token,
            "deviceType": ANDROID_TYPE,
            "originalDate": scheduled.date().isoformat(),
            "originalTime": scheduled.time().isoformat(),
            "date_time": scheduled.isoformat(),
            "timeZoneId": trigger["timeZoneId"],
            "alarmTime": int(scheduled.timestamp() * 1000),
            "version": None,
        }
        updated = alarm.get("updatedTime")
        if isinstance(updated, str):
            try:
                timestamp = datetime.fromisoformat(updated)
                if timestamp.tzinfo is not None:
                    row["lastUpdatedDate"] = int(timestamp.timestamp() * 1000)
            except ValueError:
                pass
        if isinstance(trigger.get("recurrence"), dict):
            row["recurrence"] = deepcopy(trigger["recurrence"])
        for endpoint in matched:
            serial = endpoints[endpoint]
            identity = (serial, token)
            if identity in result:
                return None
            result[identity] = {
                **row,
                "deviceSerialNumber": serial,
                "id": f"{ANDROID_TYPE}-{serial}-{token}",
            }
    return list(result.values())


def merge_mobile_alarm_rows(legacy, mobile):
    """Keep legacy rows, adding only missing mobile alarm identities."""
    keys = {
        (
            row.get("deviceSerialNumber"),
            row.get("deviceType"),
            row.get("notificationIndex"),
        )
        for row in legacy
        if row.get("type") in ("Alarm", "MusicAlarm")
    }
    return [
        *legacy,
        *(
            row
            for row in mobile
            if (row["deviceSerialNumber"], row["deviceType"], row["notificationIndex"])
            not in keys
        ),
    ]


MOBILE_TIMER_SOURCE = "_mobile_timer_v1"


def mobile_notification_serial(payload, devices):
    """Verify the source of a notification push as a discovered Android endpoint."""
    if not isinstance(payload, dict):
        return None
    identity = payload.get("dopplerId")
    if not isinstance(identity, dict):
        return None
    serial = identity.get("deviceSerialNumber")
    device_type = identity.get("deviceType")
    if (
        not isinstance(serial, str)
        or device_type != ANDROID_TYPE
        or not devices.get(serial, {}).get(MOBILE_APP)
        or devices[serial].get("deviceType") != device_type
    ):
        return None
    return serial


def mobile_timer_identity(payload, devices):
    """Accept a timer ID only from an independently discovered Android endpoint."""
    serial = mobile_notification_serial(payload, devices)
    if serial is None:
        return None
    timer_id = payload.get("notificationId")
    if not isinstance(timer_id, str) or not timer_id.endswith("_TIMER"):
        return None
    try:
        if str(UUID(timer_id[:-6])) != timer_id[:-6].lower():
            return None
    except ValueError:
        return None
    return serial, timer_id


@dataclass
class MobileTimerRun:
    """Runtime guard shared by verification and an expiry callback."""

    deadline: datetime
    cancelled: bool = False
    fired: bool = False


def mobile_timer_row(serial, timer_id, payload):
    """Project a proven timer response, keeping its absolute UTC expiration."""
    if not isinstance(payload, dict) or payload.get("id") != timer_id:
        return None
    status = payload.get("status")
    if status not in ("ON", "OFF", "DELETED", "EXPIRED", "CANCELLED", "COMPLETED"):
        return None
    row = {
        MOBILE_TIMER_SOURCE: True,
        "deviceSerialNumber": serial,
        "deviceType": ANDROID_TYPE,
        "notificationIndex": timer_id,
        "id": timer_id,
        "type": "Timer",
        "status": status,
        "version": None,
        "remainingTime": 0,
    }
    if status == "ON":
        try:
            trigger = datetime.fromisoformat(payload["triggerTime"])
            if trigger.tzinfo is None:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        row["triggerTime"] = trigger.isoformat()
    return row


def merge_mobile_timer_rows(legacy, cached, now):
    """Only publish currently active, unexpired verified timers."""
    keys = {
        (r.get("deviceSerialNumber"), r.get("notificationIndex"))
        for r in legacy
        if r.get("type") == "Timer"
    }
    return [
        *legacy,
        *(
            {
                **row,
                "remainingTime": max(
                    0,
                    int(
                        (
                            datetime.fromisoformat(row["triggerTime"]) - now
                        ).total_seconds()
                        * 1000
                    ),
                ),
            }
            for key, row in cached.items()
            if key not in keys
            and row["status"] == "ON"
            and datetime.fromisoformat(row["triggerTime"]) > now
        ),
    ]


def restore_mobile_timer_ids(data, now):
    """Read only unexpired, well-formed saved identities, never saved state."""
    if not isinstance(data, dict) or not isinstance(data.get("timers"), list):
        return {}
    result = {}
    for row in data["timers"][:32]:
        if not isinstance(row, dict):
            continue
        serial, timer_id = row.get("serial"), row.get("id")
        if not isinstance(serial, str) or not serial or len(serial) > 256:
            continue
        if not isinstance(timer_id, str) or not timer_id.endswith("_TIMER"):
            continue
        try:
            if str(UUID(timer_id[:-6])) != timer_id[:-6].lower():
                continue
            trigger = datetime.fromisoformat(row["trigger_time"])
            if trigger.tzinfo is None or trigger <= now:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        result[(serial, timer_id)] = trigger.isoformat()
    return result


def serialize_mobile_timer_ids(known):
    """Store identities and expiry bounds only, without authentication or state."""
    return {
        "timers": [
            {"serial": serial, "id": timer_id, "trigger_time": trigger}
            for (serial, timer_id), trigger in sorted(known.items())
        ][:32]
    }
