"""
Support to interface with Alexa Devices.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import date, datetime, timedelta
from json import JSONDecodeError, loads
import logging
import os
import random
import time
from typing import Any, Optional
from urllib.parse import urlparse

from alexapy import (
    AlexaAPI,
    AlexaLogin,
    AlexapyConnectionError,
    AlexapyLoginError,
    HTTP2EchoClient,
    __version__ as alexapy_version,
    hide_serial,
    obfuscate,
)
from alexapy.errors import AlexapyTooManyRequestsError
from alexapy.helpers import delete_cookie as alexapy_delete_cookie
import async_timeout
from homeassistant.components.persistent_notification import (
    async_create as async_create_persistent_notification,
    async_dismiss as async_dismiss_persistent_notification,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_URL,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import dt, slugify
import voluptuous as vol

from .account_auth import publish_authentication
from .alexa_entity import (
    _RETAINED_SAMPLE_TTL,
    AlexaEntityData,
    SampleKey,
    SampleObservation,
    get_entity_data,
    parse_alexa_entities,
    retain_entity_samples,
    sensor_polling_endpoints,
)
from .config_flow import in_progress_instances
from .connectivity import connectivity_state
from .const import (
    ALEXA_COMPONENTS,
    CONF_ACCOUNTS,
    CONF_DEBUG,
    CONF_EXCLUDE_DEVICES,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONF_INCLUDE_ALEXA_LISTS,
    CONF_INCLUDE_DEVICES,
    CONF_OAUTH,
    CONF_OTPSECRET,
    CONF_PUBLIC_URL,
    CONF_QUEUE_DELAY,
    CONF_SCAN_INTERVAL,
    DATA_ALEXAMEDIA,
    DEFAULT_DEBUG,
    DEFAULT_EXTENDED_ENTITY_DISCOVERY,
    DEFAULT_INCLUDE_ALEXA_LISTS,
    DEFAULT_PUBLIC_URL,
    DEFAULT_QUEUE_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DEPENDENT_ALEXA_COMPONENTS,
    DOMAIN,
    HTTP2_ERROR_THRESHOLD,
    ISSUE_URL,
    LAST_CALLED_429_BACKOFF_INITIAL_S,
    LAST_CALLED_429_BACKOFF_MAX_S,
    LAST_CALLED_COALESCE_WINDOW_MS,
    LAST_CALLED_CONN_BACKOFF_S,
    LAST_CALLED_DEBOUNCE_S,
    LAST_CALLED_ITEMS,
    LAST_CALLED_LOGIN_BACKOFF_S,
    LAST_CALLED_LOOKBACK_MS,
    LAST_CALLED_RETRY_DELAY_S,
    LAST_CALLED_RETRY_LIMIT,
    LAST_CALLED_STALE_FUDGE_MS,
    LAST_CALLED_SUCCESS_PACE_S,
    LAST_PING_MAX_AGE_SECONDS,
    LAST_PUSH_INACTIVITY_SECONDS,
    LOGIN_MAX_WAIT_S,
    MIN_TIME_BETWEEN_FORCED_SCANS,
    MIN_TIME_BETWEEN_SCANS,
    NOTIFICATION_COOLDOWN,
    NOTIFY_REFRESH_BACKOFF,
    NOTIFY_REFRESH_MAX_RETRIES,
    RECURRING_DAY,
    SCAN_INTERVAL,
    STARTUP_MESSAGE,
)
from .coordinator import AlexaMediaCoordinator
from .display import _DISPLAY_PENDING, _DISPLAY_RELOAD_BUDGET, _DISPLAY_RELOGIN_REPORTED
from .exceptions import TimeoutException
from .helpers import (
    _catch_login_errors,
    _existing_serials,
    alarm_just_dismissed,
    calculate_uuid,
    config_entry_option,
    get_account_for_entry_or_email,
    get_account_or_none,
    hide_email,
    iter_accounts,
    report_relogin_required,
    safe_get,
)
from .metrics import AlexaMetrics, get_metrics
from .notify import async_unload_entry as notify_async_unload_entry
from .runtime_data import AlexaRuntimeData
from .services import (
    AlexaMediaServices,
    alarm_days,
    alarm_schedule,
    next_alarm_read,
    valid_alarm_clock,
    valid_alarm_id,
)

_LOGGER = logging.getLogger(__name__)


ACCOUNT_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_URL): cv.string,
        vol.Optional(CONF_INCLUDE_DEVICES, default=[]): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional(CONF_EXCLUDE_DEVICES, default=[]): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional(CONF_SCAN_INTERVAL, default=SCAN_INTERVAL): cv.time_period,
        vol.Optional(CONF_QUEUE_DELAY, default=DEFAULT_QUEUE_DELAY): cv.positive_float,
        vol.Optional(CONF_EXTENDED_ENTITY_DISCOVERY, default=False): cv.boolean,
        vol.Optional(
            CONF_INCLUDE_ALEXA_LISTS, default=DEFAULT_INCLUDE_ALEXA_LISTS
        ): cv.boolean,
        vol.Optional(CONF_DEBUG, default=False): cv.boolean,
    }
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_ACCOUNTS): vol.All(
                    cv.ensure_list, [ACCOUNT_CONFIG_SCHEMA]
                )
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def _valid_voice_summary(summary: object) -> bool:
    """Return True if summary looks like a real spoken utterance."""
    if not isinstance(summary, str):
        return False
    summary = summary.strip()
    return bool(summary) and any(ch.isalnum() for ch in summary)


def _queue_last_called_activity(
    account: dict,
    *,
    device_serial: str,
    customer_id: str | None,
    activity_ts: int | None,
    command: str,
) -> None:
    """Queue or refresh a last_called activity candidate keyed by device/customer."""
    if not device_serial:
        return

    try:
        ts = int(activity_ts) if activity_ts is not None else 0
    except (TypeError, ValueError):
        ts = 0

    queue: list[dict] = account.setdefault("last_called_activity_queue", [])

    for item in queue:
        if (
            item.get("serial") == device_serial
            and item.get("customer_id") == customer_id
        ):
            # Keep earliest timestamp like alexa-remote does for the queued burst.
            prev_ts = int(item.get("activity_ts") or 0)
            if ts and (prev_ts == 0 or ts < prev_ts):
                item["activity_ts"] = ts
            # The newest push decides whether the hint is still worth waiting on,
            # and the count shows that a push arrived after a snapshot was taken.
            # A push without a timestamp leaves the hint with no known time.
            item["latest_activity_ts"] = (
                max(int(item.get("latest_activity_ts") or 0), ts) if ts else 0
            )
            item["pushes"] = int(item.get("pushes") or 1) + 1
            item["command"] = command
            return

    queue.append(
        {
            "serial": device_serial,
            "customer_id": customer_id,
            "activity_ts": ts,
            "latest_activity_ts": ts,
            "pushes": 1,
            "command": command,
        }
    )


def _remove_last_called_activity_entries_unless_renewed(
    account: dict,
    queue_snapshot: list[dict],
    keys: set[tuple[str, str | None]],
) -> set[tuple[str, str | None]]:
    """Remove the given queue entries unless a push renewed them since the snapshot.

    A push that arrives while the worker is awaiting the history updates the live
    entry and sets the probe event. Removing that entry would leave the worker
    with an empty queue and the new activity would never be probed.
    """
    if not keys:
        return set()
    snapshot_pushes = {
        (item.get("serial"), item.get("customer_id")): item.get("pushes")
        for item in queue_snapshot or []
    }
    removed: set[tuple[str, str | None]] = set()
    kept: list[dict] = []
    for item in account.get("last_called_activity_queue") or []:
        key = (item.get("serial"), item.get("customer_id"))
        if key in keys and item.get("pushes") == snapshot_pushes.get(key):
            removed.add(key)
            continue
        kept.append(item)
    account["last_called_activity_queue"] = kept
    return removed


def _snapshot_last_called_activity_queue(account: dict) -> list[dict]:
    """Return a shallow snapshot of queued activity entries."""
    queue = account.get("last_called_activity_queue") or []
    return [dict(item) for item in queue if isinstance(item, dict)]


def _remove_last_called_activity_queue_entries(
    account: dict, resolved_keys: set[tuple[str, str | None]]
) -> None:
    """Remove resolved queue entries by (serial, customer_id)."""
    queue = account.get("last_called_activity_queue") or []
    account["last_called_activity_queue"] = [
        item
        for item in queue
        if (
            item.get("serial"),
            item.get("customer_id"),
        )
        not in resolved_keys
    ]


def _valid_utterance_type(record: dict) -> bool:
    """Filter utterance types similar to Node-RED/alexa-remote logic."""
    utterance_type = record.get("utteranceType")
    if utterance_type in {
        "DEVICE_ARBITRATION",
        "ASR_TIMEOUT",
        "WAKE_WORD_ONLY",
    }:
        return False
    return True


def _push_healthy(account: dict) -> bool:
    """Return True if HTTP2 push is likely usable (enough to skip polling last_called)."""
    http2 = account.get("http2")
    if not http2:
        return False

    # Hard negative: the underlying transport is closed.
    client = getattr(http2, "client", None)
    if client is not None and getattr(client, "is_closed", False):
        return False

    # If alexapy has already driven error count to "give up", treat as down.
    if int(account.get("http2error") or 0) >= HTTP2_ERROR_THRESHOLD:
        return False

    last_push = float(account.get("last_push_activity") or 0.0)
    if last_push and (time.time() - last_push) > LAST_PUSH_INACTIVITY_SECONDS:
        return False

    # If we have a recent ping, that's a strong positive.
    last_ping_dt = getattr(http2, "_last_ping", None)  # private, best-effort
    if last_ping_dt:
        try:
            age = time.time() - last_ping_dt.timestamp()
            # ping is ~299s; allow generous slack for scheduler jitter.
            if age <= LAST_PING_MAX_AGE_SECONDS:
                return True
            # If ping is *very* stale, treat as suspicious but not definitive.
            # Don't force False here unless you also have other negative signals.
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.debug("Could not evaluate http2 ping age: %s", exc)

    # Unknown state: object exists and client isn't closed -> assume usable.
    return True


def _network_allowed(login_obj) -> bool:
    if login_obj.close_requested:
        return False
    if login_obj.session.closed:
        return False
    if not login_obj.status.get("login_successful"):
        return False
    return True


def _drop_listeners(unsubs) -> None:
    """Unsubscribe every listener callback in ``unsubs``."""
    for unsub in unsubs:
        unsub()


def _async_on_state_change_if_supported(config_entry, callback):
    """Register a state-change callback on Home Assistant versions that have it."""
    register = getattr(config_entry, "async_on_state_change", None)
    if register is None:
        return None
    return register(callback)


def _clear_display_relogin_marker(hass, email: str, account=None) -> None:
    """Allow a later display failure to report after account auth recovers."""
    if account is None:
        account = get_account_or_none(hass, email)
    if account is not None:
        account["display_relogin_reported"] = False
        entry = account.get("config_entry")
        entry_id = getattr(entry, "entry_id", None)
        if entry_id:
            _DISPLAY_RELOGIN_REPORTED.pop(entry_id, None)


def _pop_relogin_listeners(hass, email: str, account=None) -> None:
    """Unsubscribe the relogin listeners kept for an account, if any.

    The entry's runtime record is preferred: during reauth the login email can
    differ from the email stored in the entry, and a lookup by email would then
    miss the listeners that have to be dropped.
    """
    if account is None:
        account = get_account_or_none(hass, email)
    if account is not None:
        unsub = account.pop("relogin_state_unsub", None)
        if callable(unsub):
            unsub()
        _drop_listeners(account.pop("relogin_unsubs", ()))
        account.pop("relogin_pending", None)


def account_device_identifier(config_entry) -> tuple[str, str]:
    """Identify the account independently of its email and Echo inventory."""
    return DOMAIN, f"account_{config_entry.entry_id}"


def _register_account_device(hass, config_entry) -> None:
    """Register one virtual device for the configured account."""
    dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={account_device_identifier(config_entry)},
        name=f"Alexa Account ({config_entry.entry_id[:8]})",
        manufacturer="Amazon",
        model="Alexa Account",
    )


def _state_entity_ids(entities: dict) -> tuple[set[str], set[str]]:
    """Return the registered and enabled IDs for coordinator-polled capabilities."""
    registered = set()
    enabled = set()

    def add(entity, entity_id):
        if entity_id:
            registered.add(entity_id)
            if entity.enabled:
                enabled.add(entity_id)

    for per_serial in entities["sensor"].values():
        if not isinstance(per_serial, dict):
            continue

        for kind in ("Temperature", "Battery"):
            if sensor := per_serial.get(kind):
                add(sensor, sensor.alexa_entity_id)

        air_quality = per_serial.get("Air_Quality")
        # Older setups may store a single air-quality entity instead of a mapping.
        sensors = (
            air_quality.values() if isinstance(air_quality, dict) else (air_quality,)
        )
        for sensor in sensors:
            if sensor:
                add(sensor, getattr(sensor, "alexa_entity_id", None))

    for kind in ("light", "binary_sensor", "smart_switch"):
        for entity in entities.get(kind, []):
            # Amazon Kids binary sensors poll separately and have no Alexa entity ID.
            add(entity, getattr(entity, "alexa_entity_id", None))

    for guard in entities.get("alarm_control_panel", {}).values():
        add(guard, guard.unique_id)

    return registered, enabled


def _entity_backed_device_identifiers(account_dict: dict) -> set[str]:
    """Collect device identifier strings for devices that are backed by entities.

    Alexa Media Player historically prunes stale HA Device Registry entries by comparing
    device identifiers against the current *media_player* serials. That works for Echoes,
    but fails for entity-only devices (e.g., Amazon Indoor Air Quality Monitor) which have
    no media_player entity. Those devices would get pruned unless we also consider the
    identifiers referenced by entities we created.
    """
    identifiers: set[str] = set()

    def _collect_from_device_info(device_info) -> None:
        if not device_info:
            return
        try:
            # dr.DeviceInfo
            di_idents = getattr(device_info, "identifiers", None)
            if di_idents:
                for ident in di_idents:
                    if isinstance(ident, tuple) and len(ident) == 2:
                        identifiers.add(ident[1])
                return
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.debug("Could not extract identifiers from device_info: %s", exc)
        # dict-style device_info
        if isinstance(device_info, dict):
            di_idents = device_info.get("identifiers")
            if di_idents:
                for ident in di_idents:
                    if isinstance(ident, tuple) and len(ident) == 2:
                        identifiers.add(ident[1])

    # Recursively walk nested entity structures (dict/list/tuple/set) and collect any device_info found.
    def _walk(obj) -> None:
        if obj is None:
            return

        # Entity-ish object
        _collect_from_device_info(getattr(obj, "device_info", None))

        if isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, (list, tuple, set)):
            for v in obj:
                _walk(v)

    _walk(account_dict.get("entities", {}))
    return identifiers


def _entity_backed_serials(account: dict) -> set[str]:
    """Return serials that exist only because we created entity-backed devices.

    These serials may not be discoverable via media player inventory, but should
    still be considered 'current' so we don't prune/ignore them.
    """
    serials: set[str] = set()
    entities = account.get("entities")
    if not isinstance(entities, dict):
        return serials

    # Sensors are stored keyed by serial; this is where AIAQM lives.
    sensors = entities.get("sensor")
    if isinstance(sensors, dict):
        serials.update(s for s in sensors.keys() if isinstance(s, str) and s)

    return serials


def _select_last_called_payload_from_records(
    records: list[dict],
    queue_snapshot: list[dict],
    account: dict,
    existing_serials_local: set[str],
) -> tuple[dict | None, set[tuple[str, str | None]]]:
    """Select the best last_called payload from raw customer history records."""
    if not records or not queue_snapshot:
        return None, set()

    watermark = int(account.get("last_called_customer_history_ts") or 0)
    last_pushed_activity = account.get("last_called_last_pushed_activity") or {}

    queue_by_key = {
        (item.get("serial"), item.get("customer_id")): item
        for item in queue_snapshot
        if item.get("serial")
    }

    def _record_ts(record: dict) -> int:
        try:
            return int(record.get("creationTimestamp") or 0)
        except (TypeError, ValueError):
            return 0

    sorted_records = sorted(
        (r for r in records if isinstance(r, dict)),
        key=_record_ts,
        reverse=True,
    )

    for record in sorted_records:
        serial = record.get("deviceSerialNumber")
        if not serial or serial not in existing_serials_local:
            continue

        if not _valid_utterance_type(record):
            continue

        summary = ((record.get("description") or {}).get("summary") or "").strip()
        if not _valid_voice_summary(summary):
            continue

        try:
            ts = int(record.get("creationTimestamp") or 0)
        except (TypeError, ValueError):
            continue

        if ts <= watermark:
            continue

        if ts <= int(last_pushed_activity.get(serial) or 0):
            continue

        for key, queued in queue_by_key.items():
            queued_serial, _queued_customer = key
            queued_ts = int(queued.get("activity_ts") or 0)

            if serial != queued_serial:
                continue

            # Future enhancement: customer/user matching.
            # The push payload includes destinationUserId, but the current
            # get_customer_history_records() helper does not expose a matching
            # user identifier from the raw RVH records, so this check is currently
            # ineffective. Leave in place in case the API helper is extended later.
            #
            # if queued_customer and record.get("customerId") not in (None, queued_customer):
            #    continue

            if queued_ts and ts < (queued_ts - LAST_CALLED_STALE_FUDGE_MS):
                continue

            payload = {
                "serialNumber": serial,
                "timestamp": ts,
                "summary": summary,
                "response": (record.get("alexaResponse") or "").strip() or None,
            }
            return payload, {key}

    return None, set()


def _superseded_last_called_activity_keys(
    records: list[dict],
    queue_snapshot: list[dict],
    existing_serials_local: set[str],
) -> set[tuple[str, str | None]]:
    """Return the queued activity keys that a newer voice record has overtaken.

    A queued entry is only a hint that a device was probably spoken to. An Echo
    can push the volume/equalizer pair without any speech, so the hint never
    gets a history record of its own. Other devices are spoken to without
    pushing a hint at all: a Sonos pushes the volume change alone. Once the
    history holds a valid voice record that is newer than a hint, that hint can
    no longer name the last called device, and retrying for it only delays the
    caller.
    """
    newest_ts = 0
    for record in records or []:
        if not isinstance(record, dict):
            continue
        serial = record.get("deviceSerialNumber")
        if not serial or serial not in existing_serials_local:
            continue
        if not _valid_utterance_type(record):
            continue
        description = record.get("description")
        summary = description.get("summary") if isinstance(description, dict) else None
        if not _valid_voice_summary(summary):
            continue
        try:
            ts = int(record.get("creationTimestamp") or 0)
        except (TypeError, ValueError):
            continue
        newest_ts = max(newest_ts, ts)

    superseded: set[tuple[str, str | None]] = set()
    for item in queue_snapshot or []:
        serial = item.get("serial")
        if not serial:
            continue
        try:
            # activity_ts is the earliest push of the burst; a later push on the
            # same device renews the hint, so compare against the newest one.
            newest_push = (
                item["latest_activity_ts"]
                if "latest_activity_ts" in item
                else item.get("activity_ts")
            )
            activity_ts = int(newest_push or 0)
        except (TypeError, ValueError):
            continue
        # A hint without a timestamp cannot be ordered against the history.
        if activity_ts and newest_ts > activity_ts + LAST_CALLED_STALE_FUDGE_MS:
            superseded.add((serial, item.get("customer_id")))
    return superseded


def _drop_superseded_last_called_activity(
    account: dict,
    records: list[dict],
    queue_snapshot: list[dict],
    existing_serials_local: set[str],
) -> tuple[set[tuple[str, str | None]], bool]:
    """Remove superseded hints from the live queue.

    Return the removed keys and whether the snapshot still holds a hint worth
    retrying for. The snapshot predates the history request, so a live entry
    that received another push since then is kept: that push set the probe
    event and must still find its entry when the worker handles it.
    """
    superseded = _superseded_last_called_activity_keys(
        records, queue_snapshot, existing_serials_local
    )
    still_pending = any(
        item.get("serial")
        and (item.get("serial"), item.get("customer_id")) not in superseded
        for item in queue_snapshot or []
    )
    removed = _remove_last_called_activity_entries_unless_renewed(
        account, queue_snapshot, superseded
    )
    return removed, still_pending


def _collect_new_voice_records(
    records: list[dict],
    lower_ts: int,
    upper_ts: int,
    existing_serials_local: set[str],
) -> list[dict]:
    """Return valid voice records with lower_ts < ts <= upper_ts, oldest first."""
    found: list[dict] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        serial = record.get("deviceSerialNumber")
        if not serial or serial not in existing_serials_local:
            continue
        if not _valid_utterance_type(record):
            continue
        description = record.get("description")
        summary = description.get("summary") if isinstance(description, dict) else None
        if not _valid_voice_summary(summary):
            continue
        summary = summary.strip()
        try:
            ts = int(record.get("creationTimestamp") or 0)
        except (TypeError, ValueError):
            continue
        if not lower_ts < ts <= upper_ts:
            continue
        found.append(
            {
                "serial": serial,
                "timestamp": ts,
                "summary": summary,
                "response": str(record.get("alexaResponse") or "").strip() or None,
            }
        )
    found.sort(key=lambda item: item["timestamp"])
    return found


def _take_new_voice_records(
    account: dict,
    records: list[dict],
    upper_ts: int,
    earliest_ts: int,
    existing_serials_local: set[str],
) -> list[dict]:
    """Return voice records not yet emitted for alexa_media_voice_command."""
    watermark = int(account.get("last_called_customer_history_ts") or 0)
    floor = int(account.get("last_called_voice_floor_ts") or 0)
    if not floor:
        # Never reach below the first window, so history from before startup
        # is not replayed.
        if watermark:
            floor = watermark
        elif earliest_ts:
            floor = earliest_ts - LAST_CALLED_STALE_FUDGE_MS
        else:
            floor = upper_ts - LAST_CALLED_STALE_FUDGE_MS
        account["last_called_voice_floor_ts"] = floor

    # History can list a record after a newer one, so keep an overlap below
    # the watermark and dedupe against what was already emitted. Only while
    # this function emitted up to the watermark: refresh paths advance it
    # without emitting, and the overlap would replay their records late.
    lower_ts = max(floor, watermark)
    if watermark <= int(account.get("last_called_voice_upper_ts") or 0):
        lower_ts = max(floor, watermark - LAST_CALLED_STALE_FUDGE_MS)
    account["last_called_voice_upper_ts"] = upper_ts
    emitted: set[tuple[str, int]] = account.setdefault(
        "last_called_voice_emitted", set()
    )
    for key in [key for key in emitted if key[1] <= lower_ts]:
        emitted.discard(key)

    new_records = []
    for voice_record in _collect_new_voice_records(
        records, lower_ts, upper_ts, existing_serials_local
    ):
        key = (voice_record["serial"], voice_record["timestamp"])
        if key in emitted:
            continue
        emitted.add(key)
        new_records.append(voice_record)
    return new_records


async def async_setup(hass, config):
    """Set up the Alexa domain."""
    # Initialize metrics
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["metrics"] = AlexaMetrics(hass)
    metrics = hass.data[DOMAIN]["metrics"]
    metrics.start_boot_tracking()

    if "services" not in hass.data[DATA_ALEXAMEDIA]:

        async def _service_update_last_called(login_obj):
            """Update last_called for the account behind a login object."""
            await _async_update_last_called_global(
                hass, login_obj, login_obj.email, direct=True
            )

        def _service_schedule_notifications_refresh(
            hass, email, device_serial=None, reason="", url=None, alarm_index=None
        ):
            """Route refreshes to the requested account's setup-local worker."""
            account = get_account_or_none(hass, email, url)
            if account is None:
                return
            schedule = account.get("schedule_notifications_refresh")
            if callable(schedule):
                schedule(
                    hass,
                    email,
                    device_serial=device_serial,
                    reason=reason,
                    **({"alarm_index": alarm_index} if alarm_index is not None else {}),
                )

        hass.data[DATA_ALEXAMEDIA]["services"] = alexa_services = AlexaMediaServices(
            hass,
            functions={
                "update_last_called": _service_update_last_called,
                "schedule_notifications_refresh": _service_schedule_notifications_refresh,
            },
        )
        await alexa_services.register()

    integration = await async_get_integration(hass, DOMAIN)
    integration_name = integration.name or "<not available>"
    _LOGGER.info(
        STARTUP_MESSAGE.format(
            name=integration_name,
            ISSUE_URL=ISSUE_URL,
            DOMAIN=DOMAIN,
            version=integration.version,
            alexapy_version=alexapy_version,
        )
    )
    metrics.record_boot_stage("domain_setup")
    if DOMAIN in config:
        async_create_issue(
            hass,
            DOMAIN,
            "deprecated_yaml_configuration",
            is_fixable=False,
            issue_domain=DOMAIN,
            severity=IssueSeverity.ERROR,
            translation_key="deprecated_yaml_configuration",
            learn_more_url="https://github.com/alandtse/alexa_media_player/wiki/Configuration#configurationyaml",
        )
        _LOGGER.error(
            "YAML configuration of Alexa Media Player is no longer supported. "
            "Please remove `alexa_media` from your configuration, "
            "restart Home Assistant and use the UI to configure it instead. "
            "Settings > Devices & services > Integrations > ADD INTEGRATION"
        )
        return False
    return True


def _store_and_dispatch_last_called(
    hass: HomeAssistant,
    email: str,
    last_called: dict,
    force: bool = False,
    account=None,
    *,
    url: str | None = None,
    advance_watermark: bool = True,
) -> None:
    """Store last_called data and dispatch change event if needed.

    Shared helper used by both the closure-based update_last_called
    and the module-level _async_update_last_called_global.
    """
    stored_data = (
        account if account is not None else get_account_or_none(hass, email, url)
    )
    if stored_data is None:
        _LOGGER.debug("%s: Account removed during update, skipping", hide_email(email))
        return
    payload = dict(last_called) if isinstance(last_called, dict) else {}

    ts_raw = payload.get("timestamp")
    try:
        ts = int(ts_raw or 0)
    except (TypeError, ValueError):
        ts = 0

    if 0 < ts < 10_000_000_000:
        ts *= 1000
    if ts > 0:
        payload["timestamp"] = ts

    prev = stored_data.get("last_called")
    changed = prev != payload

    # An explicit read must leave queued voice activity eligible for the probe.
    if ts > 0 and advance_watermark:
        stored_data["last_called_customer_history_ts"] = max(
            int(stored_data.get("last_called_customer_history_ts") or 0),
            ts,
        )

    previous_ts = (prev or {}).get("timestamp")
    if ts > 0 and isinstance(previous_ts, int) and ts < previous_ts:
        return

    stored_data["last_called"] = payload

    if (
        force
        or (prev is None and last_called is not None)
        or (prev is not None and changed)
    ):
        _LOGGER.debug(
            "%s: last_called changed",
            hide_email(email),
        )
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(email)}"[0:32],
            {"last_called_change": payload},
        )


def _start_last_called_429_backoff(account: dict) -> None:
    """Record a last_called 429 on the account.

    The probe worker waits until ``last_called_probe_next_allowed`` before its
    next history read; ``last_called_probe_backoff_s`` stays above zero until a
    read succeeds, which is how a 429 cooldown is told apart from success pacing.
    """
    uk_floor = random.uniform(30.0, 63.0)  # nosec B311  # noqa: S311
    prev = float(account.get("last_called_probe_backoff_s", 0.0) or 0.0)
    backoff = (
        LAST_CALLED_429_BACKOFF_INITIAL_S
        if prev <= 0.0
        else min(prev * 2.0, LAST_CALLED_429_BACKOFF_MAX_S)
    )
    backoff = max(backoff, uk_floor)
    jitter = random.uniform(0.0, min(5.0, backoff * 0.1))  # nosec B311  # noqa: S311
    account["last_called_probe_backoff_s"] = backoff
    account["last_called_probe_next_allowed"] = time.monotonic() + backoff + jitter


def _in_last_called_429_cooldown(account: dict | None) -> bool:
    """Return True while a last_called 429 backoff is still running."""
    if not account:
        return False
    if float(account.get("last_called_probe_backoff_s", 0.0) or 0.0) <= 0.0:
        return False
    next_allowed = float(account.get("last_called_probe_next_allowed", 0.0) or 0.0)
    return time.monotonic() < next_allowed


@contextlib.asynccontextmanager
async def _last_called_history_request(account: dict) -> AsyncIterator[bool]:
    """Share the history lock and record rate limits before releasing it."""
    async with account.setdefault("last_called_api_lock", asyncio.Lock()):
        try:
            yield not _in_last_called_429_cooldown(account)
        except AlexapyTooManyRequestsError:
            _start_last_called_429_backoff(account)
            raise


async def _async_update_last_called_global(
    hass: HomeAssistant,
    login_obj,
    email: str,
    last_called: dict | None = None,
    force: bool = False,
    *,
    direct: bool = False,
) -> None:
    """Update the last called device globally (standalone function).

    This version is defined at module level for use in background tasks.
    It delegates storage/dispatch to _store_and_dispatch_last_called.
    """
    if not _network_allowed(login_obj):
        return

    account = get_account_or_none(hass, email, getattr(login_obj, "url", None))

    def _direct_account_is_current() -> bool:
        return (
            account is not None
            and not account.get("last_called_service_unloading")
            and account.get("login_obj") is login_obj
            and get_account_or_none(hass, email, getattr(login_obj, "url", None))
            is account
        )

    if direct and not _direct_account_is_current():
        return

    # If we're doing a "refresh" (no payload) and not forcing, prefer the probe worker
    # whenever it's available, regardless of http2 connection.
    if (
        (not isinstance(last_called, dict) or not last_called.get("summary"))
        and not force
        and not direct
        and account
    ):
        trigger = account.get("last_called_probe_trigger")
        if callable(trigger):
            trigger("GLOBAL_REFRESH", None)
            return

    if not isinstance(last_called, dict) or not last_called.get("summary"):
        try:
            # Do not timebox this call; alexapy may back off/sleep on 429.
            # Serialize RVH calls per account to avoid parallel rate-limited requests.
            if account is None:
                last_called = await AlexaAPI.get_last_device_serial(login_obj)
            else:
                async with _last_called_history_request(account) as allowed:
                    if (
                        not allowed
                        or not _network_allowed(login_obj)
                        or (direct and not _direct_account_is_current())
                    ):
                        return
                    last_called = await AlexaAPI.get_last_device_serial(login_obj)
                    if last_called and account.get("last_called_probe_backoff_s"):
                        account["last_called_probe_backoff_s"] = 0.0
                        account["last_called_probe_next_allowed"] = 0.0
        except asyncio.CancelledError:
            # Task cancelled during unload/shutdown; propagate cancellation.
            raise
        except AlexapyTooManyRequestsError:
            _LOGGER.debug(
                "%s: Rate limited during last_called update; skipping",
                hide_email(email),
            )
            return
        except AlexapyConnectionError as exc:
            _LOGGER.debug(
                "%s: Connection error during last_called update: %s",
                hide_email(email),
                exc,
            )
            return
        except AlexapyLoginError:
            _LOGGER.debug(
                "%s: Login error during last_called update", hide_email(email)
            )
            if not direct or _direct_account_is_current():
                report_relogin_required(hass, login_obj, email)
            return
        except TypeError:
            _LOGGER.debug(
                "%s: Error updating last_called: %s",
                hide_email(email),
                repr(last_called),
            )
            return

        if last_called is None:
            _LOGGER.debug(
                "%s: No last_called activity returned by AlexaPy",
                hide_email(email),
            )
            return

        if not isinstance(last_called, dict):
            _LOGGER.debug(
                "%s: Error updating last_called: unexpected response %s",
                hide_email(email),
                repr(last_called),
            )
            return

    if not _valid_voice_summary(last_called.get("summary")):
        _LOGGER.debug(
            "%s: Ignoring last_called with invalid summary",
            hide_email(email),
        )
        return

    if direct and not _direct_account_is_current():
        return
    if (
        account is not None
        and get_account_or_none(hass, email, getattr(login_obj, "url", None))
        is not account
    ):
        _LOGGER.debug(
            "%s: Account replaced during last_called update, skipping",
            hide_email(email),
        )
        return
    _LOGGER.debug(
        "%s: Updated last_called: %s", hide_email(email), hide_serial(last_called)
    )
    _store_and_dispatch_last_called(
        hass,
        email,
        last_called,
        force,
        account,
        url=getattr(login_obj, "url", None),
        advance_watermark=not direct,
    )
    # The probe worker refreshes DND itself; a direct read bypasses the worker.
    if direct and account is not None:
        refresh_dnd = account.get("refresh_dnd_for_last_called")
        if callable(refresh_dnd):
            await refresh_dnd(login_obj, last_called)


# @retry_async(limit=5, delay=5, catch_exceptions=True)
async def async_setup_entry(hass, config_entry):
    """Set up Alexa Media Player as config entry.

    Every per-entry value is stored on ``config_entry.runtime_data``. The
    remaining ``hass.data[DATA_ALEXAMEDIA]`` entries are domain-wide objects
    such as the service registry, in-progress config flows and the metrics
    collector.
    """
    _boot_start = time.monotonic()

    async def close_alexa_media(event=None) -> None:
        """Clean up Alexa connections."""
        _LOGGER.debug("Received shutdown request: %s", event)
        for email, runtime in iter_accounts(hass):
            await close_connections(hass, email, runtime)

    async def complete_startup(event=None) -> None:
        # pylint: disable=unused-argument
        """Run final tasks after startup."""
        _LOGGER.debug("Completing remaining startup tasks.")
        await asyncio.sleep(10)
        if hass.data[DATA_ALEXAMEDIA].get("notify_service"):
            notify = hass.data[DATA_ALEXAMEDIA].get("notify_service")
            _LOGGER.debug("Refreshing notify targets")
            await notify.async_register_services()

    def _event_is_for_entry(event) -> bool:
        """Match a relogin event to this entry's email and Amazon site."""
        if hide_email(email) != event.data.get("email"):
            return False
        return event.data.get("url") in (None, url)

    def _relogin_event_data() -> dict[str, Any]:
        return {"email": hide_email(email), "url": url}

    def _defer_relogin(account_data) -> bool:
        """Record a request while another task owns the login."""
        if account_data.get("login_in_progress"):
            account_data["relogin_pending"] = True
            _LOGGER.debug(
                "%s: Deferring relogin until the active setup finishes",
                hide_email(email),
            )
            return True
        return False

    async def relogin(event=None) -> None:
        """Relogin to Alexa."""
        if _event_is_for_entry(event):
            account_data = get_account_for_entry_or_email(hass, config_entry)
            if _defer_relogin(account_data):
                return
            uuid = (await calculate_uuid(hass, email, url))["uuid"]
            if _defer_relogin(account_data):
                return
            # Own the login while it is reset and rebuilt, so a setup attempt
            # or another relogin cannot reuse the same login_obj mid-reset.
            account_data["login_in_progress"] = True
            try:
                connectivity_state(account_data).invalidate()
                _LOGGER.debug(
                    "%s: Received relogin request: %s", hide_email(email), event
                )
                login_obj: AlexaLogin = account_data.get("login_obj")
                if login_obj is None:
                    login_obj = AlexaLogin(
                        url=url,
                        email=email,
                        password=password,
                        outputpath=hass.config.path,
                        debug=config_entry_option(
                            config_entry, CONF_DEBUG, DEFAULT_DEBUG
                        ),
                        otp_secret=account.get(CONF_OTPSECRET, ""),
                        oauth=account.get(CONF_OAUTH, {}),
                        uuid=uuid,
                        oauth_login=True,
                    )
                    account_data["login_obj"] = login_obj
                else:
                    login_obj.oauth_login = True
                await login_obj.reset()
                publish_authentication(account_data)
                if config_entry.state is ConfigEntryState.NOT_LOADED:
                    # Unloaded while reset() was suspended; do not raise a
                    # reauthentication notice or set up a removed account.
                    return
                # await login_obj.login()
                if await test_login_status(hass, config_entry, login_obj):
                    publish_authentication(account_data)
                    await setup_alexa(hass, config_entry, login_obj)
            finally:
                account_data["login_in_progress"] = False
                if account_data.pop("relogin_pending", False):
                    hass.bus.async_fire(
                        "alexa_media_relogin_required", _relogin_event_data()
                    )

    async def login_success(event=None) -> None:
        """Relogin to Alexa."""
        if _event_is_for_entry(event):
            _LOGGER.debug("Received Login success: %s", event)
            account_data = get_account_for_entry_or_email(hass, config_entry)
            login_obj: AlexaLogin = account_data.get("login_obj")
            _clear_display_relogin_marker(hass, email, account_data)
            publish_authentication(account_data)
            await setup_alexa(hass, config_entry, login_obj)

    hass.data.setdefault(DATA_ALEXAMEDIA, {})
    hass.data[DATA_ALEXAMEDIA].setdefault("config_flows", {})
    hass.data[DATA_ALEXAMEDIA].setdefault("notify_service", None)
    # The collector is removed when the last account unloads, so recreating it
    # here re-arms boot tracking at the domain lifecycle boundary: a reload
    # measures its own setup instead of the async_setup of this Home Assistant
    # run. Tracking is deliberately not re-armed for an additional account,
    # which would discard the stages already recorded for the loaded ones.
    if not isinstance(hass.data[DATA_ALEXAMEDIA].get("metrics"), AlexaMetrics):
        hass.data[DATA_ALEXAMEDIA]["metrics"] = AlexaMetrics(hass)
        hass.data[DATA_ALEXAMEDIA]["metrics"].start_boot_tracking()
    account = config_entry.data
    email = account.get(CONF_EMAIL)
    password = account.get(CONF_PASSWORD)
    url = account.get(CONF_URL)
    # The runtime data survives a setup retry, so relogin listeners and the
    # last login object stay reachable while Home Assistant retries. Home
    # Assistant detaches it when the entry unloads successfully.
    account_data = getattr(config_entry, "runtime_data", None)
    if not isinstance(account_data, AlexaRuntimeData):
        account_data = AlexaRuntimeData(config_entry=config_entry)
        config_entry.runtime_data = account_data
    account_data.config_entry = config_entry
    account_data["setup_alexa"] = setup_alexa
    # A failed probe is remembered only for one setup attempt. The runtime data
    # survives a setup retry, so clear the memo to let it probe again.
    account_data.pop("display_probe_failed", None)
    # Keep a previous attempt's relogin listeners active until this attempt
    # installs its own pair, so force_logout always has a handler.
    previous_unsubs = account_data.get("relogin_unsubs", ())
    account_data.setdefault("relogin_pending", False)

    def _schedule_pending_relogin() -> None:
        """Run a relogin deferred while this setup attempt owned the login."""

        def _fire() -> None:
            if not account_data.pop("relogin_pending", False):
                return
            if not account_data.get("relogin_unsubs"):
                # The handler did not survive this attempt; keep the request
                # for the next setup attempt.
                account_data["relogin_pending"] = True
                return
            _LOGGER.debug("%s: Running deferred relogin request", hide_email(email))
            hass.bus.async_fire("alexa_media_relogin_required", _relogin_event_data())

        with contextlib.suppress(RuntimeError):
            hass.loop.call_soon(_fire)

    @callback
    def _clear_relogin_state_on_not_loaded() -> None:
        """Drop recovery state when the entry is disabled or unloaded."""
        if config_entry.state is not ConfigEntryState.NOT_LOADED:
            return
        _stop_display_recovery(hass, email, config_entry)
        account = getattr(config_entry, "runtime_data", None)
        if account is None:
            account = get_account_or_none(hass, email, url)
        if account is not None:
            _drop_listeners(account.pop("relogin_unsubs", ()))
            account.pop("relogin_pending", None)

    if not account_data.get("relogin_state_unsub"):
        account_data["relogin_state_unsub"] = _async_on_state_change_if_supported(
            config_entry, _clear_relogin_state_on_not_loaded
        )

    # Refreshed on every attempt: the runtime data survives setup retries and
    # a failed setup, so options saved in the meantime would otherwise be lost.
    account_data["options"] = {
        CONF_INCLUDE_DEVICES: config_entry_option(
            config_entry, CONF_INCLUDE_DEVICES, ""
        ),
        CONF_EXCLUDE_DEVICES: config_entry_option(
            config_entry, CONF_EXCLUDE_DEVICES, ""
        ),
        CONF_QUEUE_DELAY: config_entry_option(
            config_entry, CONF_QUEUE_DELAY, DEFAULT_QUEUE_DELAY
        ),
        CONF_SCAN_INTERVAL: config_entry_option(
            config_entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        ),
        CONF_PUBLIC_URL: config_entry_option(
            config_entry, CONF_PUBLIC_URL, DEFAULT_PUBLIC_URL
        ),
        CONF_EXTENDED_ENTITY_DISCOVERY: config_entry_option(
            config_entry,
            CONF_EXTENDED_ENTITY_DISCOVERY,
            DEFAULT_EXTENDED_ENTITY_DISCOVERY,
        ),
        CONF_INCLUDE_ALEXA_LISTS: config_entry_option(
            config_entry, CONF_INCLUDE_ALEXA_LISTS, DEFAULT_INCLUDE_ALEXA_LISTS
        ),
        CONF_DEBUG: config_entry_option(config_entry, CONF_DEBUG, DEFAULT_DEBUG),
    }
    # A relogin may be resetting the shared login_obj; wait (bounded) for it.
    for _ in range(300):
        if not account_data.get("login_in_progress"):
            break
        await asyncio.sleep(0.1)
    else:
        # Never take over a login another task still owns; retry setup later.
        raise ConfigEntryNotReady(
            "A relogin is still in progress; retrying setup shortly"
        )
    account_data["login_in_progress"] = True
    try:
        uuid_dict = await calculate_uuid(hass, email, url)
        uuid = uuid_dict["uuid"]
        account_data["second_account_index"] = uuid_dict["index"]
        login: AlexaLogin = account_data.get("login_obj")
        if login is None:
            login = AlexaLogin(
                url=url,
                email=email,
                password=password,
                outputpath=hass.config.path,
                debug=config_entry_option(config_entry, CONF_DEBUG, DEFAULT_DEBUG),
                otp_secret=account.get(CONF_OTPSECRET, ""),
                oauth=account.get(CONF_OAUTH, {}),
                uuid=uuid,
                oauth_login=True,
            )
        account_data["login_obj"] = login
        account_data["last_push_activity"] = 0

        if not account_data["second_account_index"]:
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_alexa_media)
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, complete_startup)
    except asyncio.CancelledError:
        account_data["login_in_progress"] = False
        raise
    except Exception:
        account_data["login_in_progress"] = False
        if account_data.get("relogin_pending"):
            _schedule_pending_relogin()
        raise
    try:
        # Register before the login attempt so force_logout always reaches a
        # handler. While this attempt owns the login, the handler records a
        # pending request instead of racing the active login.
        relogin_unsub = hass.bus.async_listen("alexa_media_relogin_required", relogin)
        account_data["relogin_unsubs"] = (relogin_unsub,)
        _drop_listeners(previous_unsubs)
        _t = time.monotonic()
        cookies = await login.load_cookie()
        # login(cookies=...) validates the saved cookies once, adopts the API
        # cookies and CSRF, and only then falls back to refresh-token and
        # credential recovery. A separate probe would validate them twice.
        try:
            async with async_timeout.timeout(LOGIN_MAX_WAIT_S):
                await login.login(cookies=cookies)
        except (RuntimeError, ValueError) as err:
            if "Session is closed" in str(err) or "unrecoverable" in str(err):
                _LOGGER.warning(
                    "Alexa Media Player session is closed. Triggering Re-authentication flow."
                )
                # This tells Home Assistant to show a persistent notification requiring reauth
                raise ConfigEntryAuthFailed(
                    "Amazon session closed. Please reconfigure your credentials."
                ) from err
            raise
        except asyncio.TimeoutError as err:
            # An interrupted login can leave partial request state on the
            # client, which alexapy resumes from on the next attempt. Keep the
            # runtime data (and its relogin listeners) but drop the client so
            # the retry builds a fresh one; the saved cookie is left in place.
            with contextlib.suppress(Exception):
                await login.close()
            account_data.pop("login_obj", None)
            raise ConfigEntryNotReady(
                f"Login did not complete within {LOGIN_MAX_WAIT_S:.0f}s"
            ) from err
        _LOGGER.debug("[BOOT] login completed in %.2fs", time.monotonic() - _t)
        _t = time.monotonic()
        login_success_unsub = hass.bus.async_listen(
            "alexa_media_relogin_success", login_success
        )
        # Kept on the account instead of the entry: Home Assistant drops entry
        # on_unload callbacks on every setup retry, but force_logout must keep
        # reaching a handler while the account is retrying or reauthorizing.
        account_data["relogin_unsubs"] = (relogin_unsub, login_success_unsub)
        if await test_login_status(hass, config_entry, login):
            _clear_display_relogin_marker(hass, email, account_data)
            publish_authentication(account_data)
            _LOGGER.debug("[BOOT] test_login_status in %.2fs", time.monotonic() - _t)
            _t = time.monotonic()
            await setup_alexa(hass, config_entry, login)
            # Drop the pair when the entry unloads, including a setup that
            # succeeded through the relogin event path. Registered only after a
            # successful setup so a retry keeps the listeners it needs.
            config_entry.async_on_unload(
                lambda: _drop_listeners(account_data.pop("relogin_unsubs", ()))
            )
            # Registered once the entry has loaded, so that Home Assistant
            # removes it on unload. Any earlier and each setup retry, or failed
            # login check, would leave another copy on the entry.
            config_entry.async_on_unload(
                config_entry.add_update_listener(update_listener)
            )
            _LOGGER.debug(
                "[BOOT] setup_entry total: %.2fs", time.monotonic() - _boot_start
            )
            return True
        # The entry is not loaded. Release the session; keep the relogin
        # listener only when a deferred recovery request still needs it.
        try:
            await login.close()
        except Exception as err:  # pylint: disable=broad-except
            # Keep the login and its listeners so close_connections() can retry
            # the cleanup and force_logout still reaches a handler.
            _LOGGER.warning(
                "%s: Could not close login after a failed setup; "
                "keeping it for unload cleanup: %s",
                hide_email(email),
                err,
            )
        else:
            if not account_data.get("relogin_pending"):
                _drop_listeners(account_data.pop("relogin_unsubs", ()))
            account_data.pop("login_obj", None)
        return False
    except AlexapyConnectionError as err:
        raise ConfigEntryNotReady(str(err) or "Connection Error during login") from err
    finally:
        account_data["login_in_progress"] = False
        if account_data.get("relogin_pending"):
            _schedule_pending_relogin()


async def _async_get_devices(hass, login):
    """Fetch devices without AlexaPy's email-keyed fallback crossing accounts."""
    locks = hass.data[DATA_ALEXAMEDIA].setdefault("device_fetch_locks", {})
    async with locks.setdefault(login.email, asyncio.Lock()):
        # Every fetch takes the lock, so none can refill the cache after a
        # clear. With a shared email the fallback list may belong to the other
        # entry; drop it so an unusable response yields no devices.
        if sum(1 for email, _ in iter_accounts(hass) if email == login.email) > 1:
            AlexaAPI.devices.pop(login.email, None)
        return await AlexaAPI.get_devices(login)


async def _run_deferred_dnd_update(
    hass: HomeAssistant,
    account_data,
    email: str,
    login_obj,
    *,
    lock: asyncio.Lock,
    pending: dict[str, bool],
    last_run_times: dict[str, datetime],
    tasks: dict[str, asyncio.Task],
    refresh,
    sleep=asyncio.sleep,
) -> None:
    """Run one deferred DND refresh for the entry that scheduled it.

    The task outlives the push event that started it, so it resolves the login
    from its own runtime record and gives up if that record was unloaded or
    replaced in the meantime.
    """
    try:
        while True:
            async with lock:
                if not pending.get(email, False):
                    tasks.pop(email, None)
                    return

                last_run = last_run_times.get(email)
                now = datetime.utcnow()

                remaining = 0.0
                if last_run is not None:
                    elapsed = now - last_run
                    if elapsed < MIN_TIME_BETWEEN_SCANS:
                        remaining = (MIN_TIME_BETWEEN_SCANS - elapsed).total_seconds()

            if remaining > 0:
                _LOGGER.debug(
                    "%s: Deferred DND update sleeping %.3fs until cooldown expires",
                    hide_email(email),
                    remaining,
                )
                await sleep(remaining)

            async with lock:
                if not pending.get(email, False):
                    tasks.pop(email, None)
                    return

                last_run = last_run_times.get(email)
                now = datetime.utcnow()
                if last_run is not None and (now - last_run) < MIN_TIME_BETWEEN_SCANS:
                    # Another update snuck in or timing was slightly early; loop and re-evaluate.
                    continue

                pending[email] = False
                tasks.pop(email, None)

            entry = account_data.get("config_entry")
            if (
                entry is None
                or getattr(entry, "runtime_data", None) is not account_data
            ):
                _LOGGER.debug(
                    "%s: Skipping scheduled forced DND update: runtime detached",
                    hide_email(email),
                )
                return

            live_login = account_data.get("login_obj")
            if not live_login:
                _LOGGER.debug(
                    "%s: Skipping scheduled forced DND update: login_obj missing",
                    hide_email(email),
                )
                return

            _LOGGER.debug(
                "%s: Executing scheduled forced DND update",
                hide_email(email),
            )
            await refresh(live_login)
            return

    except asyncio.CancelledError:
        _LOGGER.debug("%s: Deferred DND update task cancelled", hide_email(email))
        raise
    finally:
        # Plain container cleanup: a second cancellation must not stop it, and
        # the identity checks keep newer tasks in place.
        task = tasks.get(email)
        if task is asyncio.current_task():
            tasks.pop(email, None)
        deferred_tasks = account_data.get("deferred_dnd_tasks")
        if deferred_tasks is not None:
            deferred_tasks.discard(asyncio.current_task())


async def setup_alexa(hass, config_entry, login_obj: AlexaLogin):
    # pylint: disable=too-many-statements,too-many-locals
    """Set up a alexa api based on host parameter."""

    debug = config_entry_option(config_entry, CONF_DEBUG, DEFAULT_DEBUG)

    # Record metrics
    metrics = get_metrics(hass)
    email = login_obj.email
    account_data = get_account_for_entry_or_email(hass, config_entry)
    account_data.pop("display_reload_scheduled", None)
    _register_account_device(hass, config_entry)

    def _owned_account():
        """Return the runtime record for this login's email and Amazon site.

        Another entry can share the email on a different site, so an email
        lookup alone cannot tell which account a closure belongs to.
        """
        return get_account_or_none(hass, email, getattr(login_obj, "url", None))

    if metrics:
        metrics.record_boot_stage(f"setup_alexa_start_{hide_email(email)}")

    # Initialize throttling state and lock
    dnd_update_lock = asyncio.Lock()
    account_data.setdefault("dnd_updates_stopped", False)
    last_dnd_update_times: dict[str, datetime] = {}
    pending_dnd_updates: dict[str, bool] = {}
    scheduled_dnd_tasks: dict[str, asyncio.Task] = {}

    discovery_login = None
    polling_endpoints = []
    bootstrap_pending = True
    # The coordinator clears its published data when authentication is unavailable.
    last_good_entity_state: AlexaEntityData = {}
    # When each retained capability was last reported, so a device that stops
    # answering expires instead of being republished indefinitely.
    last_entity_state_seen: dict[tuple[str, SampleKey], SampleObservation] = {}
    entity_poll_sequence = 0

    async def poll_entity_data(login, entity_ids):
        """Fetch current samples with this login's discovery snapshot."""
        return await get_entity_data(
            login,
            entity_ids,
            endpoints=polling_endpoints if login is discovery_login else None,
        )

    async def async_update_data() -> Optional[AlexaEntityData]:
        # noqa pylint: disable=too-many-branches
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.

        This will ping Alexa API to identify all devices, bluetooth, and the last
        called device.

        If any guards, sensors, switches or lights are configured, their current state will be acquired.
        This data is returned directly so that it is available on the coordinator.

        This will add new devices and services when discovered. By default this
        runs every SCAN_INTERVAL seconds unless another method calls it. if
        push is connected, it will increase the delay 10-fold between updates.
        While throttled at MIN_TIME_BETWEEN_SCANS, care should be taken to
        reduce the number of runs to avoid flooding. Slow changing states
        should be checked here instead of in spawned components like
        media_player since this object is one per account.
        Each AlexaAPI call generally results in two webpage requests.
        """
        nonlocal bootstrap_pending, discovery_login, entity_poll_sequence
        nonlocal last_good_entity_state, last_entity_state_seen, polling_endpoints
        # Stamp the refresh when it starts, not when it merges: a slow response
        # can arrive after a later refresh already published newer samples.
        entity_poll_sequence += 1
        poll_sequence = entity_poll_sequence
        entity_poll_started = time.monotonic()
        email = config.get(CONF_EMAIL)
        account = _owned_account()
        if not account:
            return None

        connectivity = connectivity_state(account)
        login_obj = account.get("login_obj")
        if not login_obj or not _network_allowed(login_obj):
            connectivity.invalidate()
            return None
        connectivity_generation = connectivity.generation
        # AlexaPy returns this same list on its no-data cache fallback.
        previous_api_devices = AlexaAPI.devices.get(email)
        existing_serials = set(_existing_serials(hass, login_obj))
        existing_serials |= _entity_backed_serials(account)
        existing_entities = account["entities"]["media_player"].values()
        auth_info = account.get("auth_info")
        new_devices = account["new_devices"]
        extended_entity_discovery = account["options"].get(
            CONF_EXTENDED_ENTITY_DISCOVERY
        )
        should_get_network = account["should_get_network"]
        use_graphql = callable(getattr(AlexaAPI, "get_entity_state_gql", None))
        if use_graphql and discovery_login is not login_obj:
            discovery_login = None
            polling_endpoints = []
            should_get_network = True
        first_run = account["first_run"]
        network_discovery_failed = False
        devices = {}
        bluetooth = {}
        preferences = {}
        dnd = {}
        notification_states = []
        ascending_alarm_states = None
        entity_state = {}

        # Try to get cached data for faster boot
        entry_id = config_entry.entry_id if config_entry else ""
        cache_key_prefix = f"{email}_{entry_id}"
        cached_devices = None
        _used_cached_devices = False
        if metrics:
            cached_devices = metrics.api_cache.get(f"{cache_key_prefix}_devices")

        _PER_TASK_TIMEOUT = 45

        async def _timed(coro, fallback, label):
            """Wrap a coroutine with a per-task timeout and a safe fallback.

            Allows asyncio.gather() to complete even when one slow API call
            hangs due to backoff retries.  The outer 90s backstop still guards
            the whole block.
            """
            try:
                return await asyncio.wait_for(coro, timeout=_PER_TASK_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "%s: API call '%s' timed out after %ds; using default",
                    hide_email(email),
                    label,
                    _PER_TASK_TIMEOUT,
                )
                return fallback

        if cached_devices and not new_devices:
            _LOGGER.debug("%s: Using cached devices data", hide_email(email))
            # NOTE: DataCache returns direct references. We intentionally enrich device dicts
            # in-place each refresh cycle (bluetooth_state/locale/dnd/etc.).
            devices = cached_devices
            _used_cached_devices = True
            # Still need fresh bluetooth, preferences, and DND
            tasks = [
                _timed(AlexaAPI.get_bluetooth(login_obj), {}, "get_bluetooth"),
                _timed(
                    AlexaAPI.get_device_preferences(login_obj),
                    {},
                    "get_device_preferences",
                ),
                _timed(AlexaAPI.get_dnd_state(login_obj), {}, "get_dnd_state"),
                _timed(
                    AlexaAPI.get_notification_states(login_obj),
                    [],
                    "get_notification_states",
                ),
                _timed(
                    AlexaAPI.get_ascending_alarm_states(login_obj),
                    None,
                    "get_ascending_alarm_states",
                ),
            ]
        else:
            tasks = [
                _async_get_devices(hass, login_obj),
                _timed(AlexaAPI.get_bluetooth(login_obj), {}, "get_bluetooth"),
                _timed(
                    AlexaAPI.get_device_preferences(login_obj),
                    {},
                    "get_device_preferences",
                ),
                _timed(AlexaAPI.get_dnd_state(login_obj), {}, "get_dnd_state"),
                _timed(
                    AlexaAPI.get_notification_states(login_obj),
                    [],
                    "get_notification_states",
                ),
                _timed(
                    AlexaAPI.get_ascending_alarm_states(login_obj),
                    None,
                    "get_ascending_alarm_states",
                ),
            ]
        if new_devices:
            tasks.append(AlexaAPI.get_authentication(login_obj))

        registered_at_start, entities_to_monitor = _state_entity_ids(
            account["entities"]
        )
        bootstrap_ids: set[str] | None = None
        if entities_to_monitor:
            tasks.append(poll_entity_data(login_obj, list(entities_to_monitor)))

        if should_get_network:
            tasks.append(
                AlexaAPI.get_devices_gql(login_obj)
                if use_graphql
                else AlexaAPI.get_network_details(login_obj)
            )

        optional_task_results = []
        try:
            if tasks:
                async with async_timeout.timeout(90):
                    start_fetch = time.monotonic()
                    if _used_cached_devices:
                        (
                            bluetooth,
                            preferences,
                            dnd,
                            notification_states,
                            ascending_alarm_states,
                            *optional_task_results,
                        ) = await asyncio.gather(*tasks)
                    else:
                        (
                            devices,
                            bluetooth,
                            preferences,
                            dnd,
                            notification_states,
                            ascending_alarm_states,
                            *optional_task_results,
                        ) = await asyncio.gather(*tasks)

                    fetch_time = time.monotonic() - start_fetch
                    _LOGGER.debug(
                        "[BOOT] API fetch (%d tasks, cached=%s) in %.2fs",
                        len(tasks) if tasks else 0,
                        _used_cached_devices,
                        fetch_time,
                    )
                    # Record API call metrics
                    if metrics:
                        metrics.record_api_call("initial_fetch", fetch_time)
                        # Cache devices for faster next boot.
                        # Skip if devices is empty (timed-out fallback) to avoid
                        # caching a stale empty list that would persist across boots.
                        if not _used_cached_devices and devices:
                            metrics.api_cache.cache_set(
                                f"{cache_key_prefix}_devices", devices
                            )

                    _t_post = time.monotonic()
                    if should_get_network:
                        if not optional_task_results:
                            network_discovery_failed = True
                        else:
                            _LOGGER.info(
                                "%s: Network Discovery: Checking", hide_email(email)
                            )
                            api_devices = optional_task_results.pop()
                            if use_graphql:
                                endpoint_rows = api_devices
                                api_devices = (
                                    [
                                        row["legacyAppliance"]
                                        for row in endpoint_rows
                                        if isinstance(row, dict)
                                        and isinstance(row.get("legacyAppliance"), dict)
                                    ]
                                    if isinstance(endpoint_rows, list)
                                    else []
                                )
                            if not api_devices:
                                network_discovery_failed = True
                                _LOGGER.warning(
                                    "%s: Network Discovery: AlexaAPI returned an unexpected response. Retrying on next polling cycle",
                                    hide_email(email),
                                )
                            else:
                                _LOGGER.debug(
                                    "%s: Network Discovery: Success, processing response",
                                    hide_email(email),
                                )
                                # Only process this once after success
                                account_data["should_get_network"] = False

                                # Discard the entities_to_monitor results since we now have full network details
                                if entities_to_monitor and optional_task_results:
                                    optional_task_results.pop()
                                    entities_to_monitor.clear()

                                alexa_entities = parse_alexa_entities(
                                    api_devices,
                                    debug=account_data["options"].get(
                                        CONF_DEBUG, False
                                    ),
                                )
                                account_data["devices"].update(alexa_entities)
                                if use_graphql:
                                    polling_endpoints = sensor_polling_endpoints(
                                        endpoint_rows, alexa_entities
                                    )
                                    discovery_login = login_obj

                                _entities_to_monitor = set()
                                for type_of_entity, entities in alexa_entities.items():
                                    if (
                                        type_of_entity
                                        in {
                                            "guard",
                                            "temperature",
                                            "air_quality",
                                            "aiaqm",
                                        }
                                        or extended_entity_discovery
                                    ):
                                        for entity in entities:
                                            _entities_to_monitor.add(entity.get("id"))
                                            _LOGGER.debug(
                                                "Monitoring: %s", entity.get("name")
                                            )
                                _LOGGER.debug(
                                    "%s: Network Discovery: %s entities will be monitored",
                                    hide_email(email),
                                    len(list(_entities_to_monitor)),
                                )
                                if bootstrap_pending:
                                    registered, _ = _state_entity_ids(
                                        account["entities"]
                                    )
                                    bootstrap_ids = (
                                        _entities_to_monitor
                                        - registered_at_start
                                        - registered
                                    )
                                # Use shorter timeout for entity data to avoid blocking
                                _t_ed = time.monotonic()
                                try:
                                    entity_state = await asyncio.wait_for(
                                        poll_entity_data(
                                            login_obj,
                                            list(_entities_to_monitor),
                                        ),
                                        timeout=10.0,
                                    )
                                except asyncio.TimeoutError:
                                    _LOGGER.warning(
                                        "%s: get_entity_data timed out after 10s, "
                                        "entity states will be fetched on next cycle",
                                        hide_email(email),
                                    )
                                _LOGGER.debug(
                                    "[BOOT] get_entity_data (network) in %.2fs",
                                    time.monotonic() - _t_ed,
                                )

                if entities_to_monitor and optional_task_results:
                    entity_state = optional_task_results.pop()
                    _LOGGER.debug(
                        "%s: Processing %s entities to monitor",
                        hide_email(email),
                        len(list(entities_to_monitor)),
                    )

                if new_devices and optional_task_results:
                    auth_info = optional_task_results.pop()
                    _LOGGER.debug(
                        "%s: Found %s devices, %s bluetooth",
                        hide_email(email),
                        len(devices) if devices is not None else "",
                        (
                            len(bluetooth.get("bluetoothStates", []))
                            if bluetooth is not None
                            else ""
                        ),
                    )

                # Process notifications in background to avoid blocking boot
                # (process_notifications has a 4s sleep + API call)
                _LOGGER.debug(
                    "[BOOT] post-fetch processing in %.2fs", time.monotonic() - _t_post
                )

                existing_notif_task = account_data.get("notifications_init_task")
                if existing_notif_task and not existing_notif_task.done():
                    _LOGGER.debug(
                        "%s: Notifications background task already running, skipping",
                        hide_email(email),
                    )
                else:

                    async def _bg_process_notifications():
                        try:
                            await process_notifications(login_obj)
                        except (
                            AlexapyConnectionError,
                            AlexapyLoginError,
                            asyncio.TimeoutError,
                            JSONDecodeError,
                        ):
                            _LOGGER.debug(
                                "%s: Background notifications failed, retrying once",
                                hide_email(email),
                            )
                            try:
                                await asyncio.sleep(5)
                                await process_notifications(login_obj)
                            except (
                                AlexapyConnectionError,
                                AlexapyLoginError,
                                asyncio.TimeoutError,
                                JSONDecodeError,
                            ):
                                _LOGGER.debug(
                                    "%s: Background notifications retry failed",
                                    hide_email(email),
                                )

                    account_data["notifications_init_task"] = (
                        hass.async_create_background_task(
                            _bg_process_notifications(),
                            f"{DOMAIN}_notifications_init",
                        )
                    )

        except (AlexapyLoginError, JSONDecodeError):
            connectivity.invalidate()
            _LOGGER.debug(
                "%s: Alexa API disconnected; attempting to relogin : status %s",
                hide_email(email),
                login_obj.status,
            )
            if login_obj.status:
                hass.bus.async_fire(
                    "alexa_media_relogin_required",
                    event_data={"email": hide_email(email), "url": login_obj.url},
                )
            return None
        except asyncio.CancelledError:
            # Task cancelled during unload/shutdown; propagate cancellation.
            raise

        _t_proc = time.monotonic()
        new_alexa_clients = []  # list of newly discovered device names
        exclude_filter = []
        include_filter = []

        for device in devices:
            serial = device["serialNumber"]
            dev_name = device["accountName"]
            if include and dev_name not in include:
                include_filter.append(dev_name)
                if "appDeviceList" in device:
                    for app in device["appDeviceList"]:
                        account_data["excluded"][app["serialNumber"]] = device
                account_data["excluded"][serial] = device
                continue
            if exclude and dev_name in exclude:
                exclude_filter.append(dev_name)
                if "appDeviceList" in device:
                    for app in device["appDeviceList"]:
                        account_data["excluded"][app["serialNumber"]] = device
                account_data["excluded"][serial] = device
                continue

            if (
                dev_name not in include_filter
                and device.get("capabilities")
                and not any(
                    x in device["capabilities"]
                    for x in ["MUSIC_SKILL", "TIMERS_AND_ALARMS", "REMINDERS"]
                )
            ):
                # skip devices without music or notification skill
                _LOGGER.debug("Excluding %s for lacking capability", dev_name)
                continue

            if bluetooth is not None and "bluetoothStates" in bluetooth:
                for b_state in bluetooth["bluetoothStates"]:
                    if serial == b_state["deviceSerialNumber"]:
                        device["bluetooth_state"] = b_state
                        break

            if preferences is not None and "devicePreferences" in preferences:
                for dev in preferences["devicePreferences"]:
                    if dev["deviceSerialNumber"] == serial:
                        device["locale"] = dev["locale"]
                        device["timeZoneId"] = dev["timeZoneId"]
                        _LOGGER.debug(
                            "%s: Locale %s timezone %s",
                            dev_name,
                            device["locale"],
                            device["timeZoneId"],
                        )
                        break

            if dnd is not None and "doNotDisturbDeviceStatusList" in dnd:
                for dev in dnd["doNotDisturbDeviceStatusList"]:
                    if dev["deviceSerialNumber"] == serial:
                        device["dnd"] = dev["enabled"]
                        _LOGGER.debug("%s: DND %s", dev_name, device["dnd"])
                        account_data["devices"]["switch"].setdefault(serial, {})[
                            "dnd"
                        ] = True
                        break

            # A failed read keeps the last state
            if ascending_alarm_states is None:
                last = account_data["devices"]["media_player"].get(serial, {})
                if "ascending_alarm" in last:
                    device["ascending_alarm"] = last["ascending_alarm"]
            else:
                device.pop("ascending_alarm", None)
                if "ASCENDING_ALARM_VOLUME" in device.get("capabilities", []):
                    for dev in ascending_alarm_states:
                        if (
                            dev.get("deviceSerialNumber") == serial
                            and "ascendingAlarmEnabled" in dev
                        ):
                            device["ascending_alarm"] = dev["ascendingAlarmEnabled"]
                            break

            # Cached devices keep the last volume, so drop it if this refresh has none
            device.pop("notification_volume", None)
            # Speaker groups report a volume too, but can't ring alarms
            if "TIMERS_AND_ALARMS" in device.get("capabilities", []):
                for dev in notification_states or []:
                    if (
                        dev.get("deviceSerialNumber") == serial
                        and "volumeLevel" in dev
                        and "softwareVersion" in dev
                    ):
                        device["notification_volume"] = dev["volumeLevel"]
                        device["notification_software_version"] = dev["softwareVersion"]
                        account_data["devices"]["number"].setdefault(
                            serial, {"notification_volume": True}
                        )
                        break

            account_data["auth_info"] = device["auth_info"] = auth_info
            account_data["devices"]["media_player"][serial] = device

            if serial not in existing_serials:
                new_alexa_clients.append(dev_name)
            elif (
                serial in existing_serials
                and account_data["entities"]["media_player"].get(serial)
                and account_data["entities"]["media_player"].get(serial).enabled
            ):
                await (
                    account_data["entities"]["media_player"]
                    .get(serial)
                    .refresh(device, skip_api=True)
                )
        connectivity.inventory(
            devices,
            connectivity_generation,
            cached=_used_cached_devices,
            previous_inventory=previous_api_devices,
        )
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(email)}"[0:32],
            {"availability_update": True},
        )
        _LOGGER.debug(
            "%s: Existing: %s New: %s;"
            " Filtered out by not being in include: %s "
            "or in exclude: %s",
            hide_email(email),
            list(existing_entities),
            new_alexa_clients,
            include_filter,
            exclude_filter,
        )

        _LOGGER.debug("[BOOT] device processing in %.2fs", time.monotonic() - _t_proc)

        if new_alexa_clients:
            cleaned_config = config.copy()
            cleaned_config.pop(CONF_PASSWORD, None)
            # CONF_PASSWORD contains sensitive info which is no longer needed
            # Load multiple platforms in parallel using async_forward_entry_setups
            _LOGGER.debug("Loading platforms: %s", ", ".join(ALEXA_COMPONENTS))
            try:
                _t = time.monotonic()
                await hass.config_entries.async_forward_entry_setups(
                    config_entry, ALEXA_COMPONENTS
                )
                _LOGGER.debug("[BOOT] platform loading in %.2fs", time.monotonic() - _t)
                if metrics:
                    metrics.record_boot_stage(f"platforms_loaded_{hide_email(email)}")
            except (asyncio.TimeoutError, TimeoutException) as ex:
                _LOGGER.error(f"Error while loading platforms: {ex}")
                raise ConfigEntryNotReady(
                    f"Timeout while loading platforms: {ex}"
                ) from ex

        account_data["new_devices"] = False
        # prune stale devices only when network discovery did not fail
        if network_discovery_failed:
            _LOGGER.debug(
                "%s: Skipping stale device pruning because network discovery failed",
                hide_email(email),
            )
        else:
            device_registry = dr.async_get(hass)
            entity_backed_ids = _entity_backed_device_identifiers(account_data)
            for device_entry in dr.async_entries_for_config_entry(
                device_registry, config_entry.entry_id
            ):
                for _, identifier in device_entry.identifiers:
                    if (
                        identifier in account_data["devices"]["media_player"]
                        or identifier
                        in map(
                            lambda x: slugify(f"{x}_{email}"),
                            account_data["devices"]["media_player"].keys(),
                        )
                        or identifier in entity_backed_ids
                        or identifier == account_device_identifier(config_entry)[1]
                    ):
                        break
                else:
                    device_registry.async_remove_device(device_entry.id)
                    _LOGGER.debug(
                        "%s: Removing stale device %s",
                        hide_email(email),
                        device_entry.name,
                    )

        await login_obj.save_cookiefile()
        if login_obj.access_token:
            hass.config_entries.async_update_entry(
                config_entry,
                data={
                    **config_entry.data,
                    CONF_OAUTH: {
                        "access_token": login_obj.access_token,
                        "refresh_token": login_obj.refresh_token,
                        "expires_in": login_obj.expires_in,
                        "mac_dms": login_obj.mac_dms,
                        "code_verifier": login_obj.code_verifier,
                        "authorization_code": login_obj.authorization_code,
                    },
                },
            )

        if first_run or not _push_healthy(account):
            if _network_allowed(login_obj):
                trigger = account.get("last_called_probe_trigger")
                if callable(trigger):
                    trigger("POLL_REFRESH", None)
                else:
                    # fallback if probe not initialized for some reason
                    hass.async_create_background_task(
                        _async_update_last_called_global(hass, login_obj, email),
                        f"{DOMAIN}_last_called_poll_{hide_email(email)}",
                    )
                account_data["first_run"] = False

        if connectivity_generation >= connectivity._invalidated_generation:
            connectivity.account_available = True
        connectivity.notify()
        # Merge only after the final await so another refresh's samples are visible.
        registered, monitored = _state_entity_ids(account["entities"])
        if bootstrap_pending and bootstrap_ids is not None:
            # The first successful discovery can seed entities before registration.
            monitored.update(bootstrap_ids - registered)
            bootstrap_pending = False
        last_good_entity_state, last_entity_state_seen = retain_entity_samples(
            monitored,
            last_good_entity_state,
            last_entity_state_seen,
            entity_state,
            poll_sequence=poll_sequence,
            now=entity_poll_started,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        return last_good_entity_state

    def settle_alarm_edit(key, item):
        """Use the same reconciliation for partial and complete publications."""
        expected = account_data.get("expected_alarm_schedules", {})
        if (
            item
            and key in expected
            and expected[key].alarm_id == item.get("id")
            and (
                expected[key].restored_at is not None or not expected[key].settled(item)
            )
        ):
            return
        account_data.get("unsettled_edits", set()).discard(key)
        expected.pop(key, None)

    def prior_alarm(key, previous):
        """Use the pre-disable status only for detecting a concurrent dismissal."""
        baseline = account_data.get("alarm_before_disable", {}).get(key)
        if (
            baseline
            and baseline.get("id") == previous.get("id")
            and baseline.get("version") == previous.get("version")
        ):
            return baseline
        return previous

    def changed_alarms(snapshot):
        """Keep unaffected alarms eligible on a partially updated Echo."""
        before = snapshot or {}
        current = account_data.get("notifications") or {}
        changed = set()
        for serial in before.keys() | current.keys():
            if serial == "process_timestamp" or before.get(serial) is current.get(
                serial
            ):
                continue
            old = safe_get(before, [serial, "Alarm"], {})
            new = safe_get(current, [serial, "Alarm"], {})
            changed.update(
                (serial, index)
                for index in old.keys() | new.keys()
                if old.get(index) is not new.get(index)
            )
        return changed

    def notification_time(record):
        """Older Echos report epoch milliseconds instead of a local clock."""
        date, clock = record.get("originalDate"), record.get("originalTime")
        if isinstance(date, str) and valid_alarm_clock(clock):
            try:
                return datetime.fromisoformat(f"{date} {clock}").isoformat(
                    sep=" ", timespec="milliseconds"
                )
            except ValueError:
                pass
        stamp = record.get("alarmTime")
        if type(stamp) not in (int, float) or stamp <= 0:
            return None
        try:
            return dt.as_local(datetime.fromtimestamp(stamp / 1000, tz=dt.UTC))
        except (OverflowError, OSError, ValueError):
            return None

    def valid_recurrence(record):
        """Check the fields consumed by the recurring alarm sensor."""
        rule = record.get("rRuleData")
        if rule is not None:
            if not isinstance(rule, dict):
                return False
            days = rule.get("byWeekDays")
            if days is not None and (
                not isinstance(days, list)
                or any(
                    not isinstance(day, str) or day not in RECURRING_DAY for day in days
                )
            ):
                return False
            triggers = rule.get("nextTriggerTimes")
            if triggers is not None and not isinstance(triggers, list):
                return False
        if not isinstance(record.get("recurringPattern"), (str, type(None))):
            return False
        return True

    def usable_schedule(record):
        return notification_time(record) if valid_recurrence(record) else None

    def deleted_alarm(serial, record):
        alarm_id = record.get("id")
        return isinstance(alarm_id, (str, int)) and (
            serial,
            alarm_id,
        ) in account_data.get("deleted_alarms", {})

    def alarm_record(record, previous):
        """Keep a known schedule for an explicit OFF with missing time fields."""
        when = usable_schedule(record)
        if when is not None:
            return {**record, "date_time": when}
        if (
            record.get("status") == "OFF"
            and previous
            and previous.get("id") == record.get("id")
            and usable_schedule(previous) is not None
        ):
            return {
                **previous,
                "status": "OFF",
                "version": record.get("version"),
                "date_time": usable_schedule(previous),
            }
        return None

    # An index-only confirmation advances the schedule but does not prove
    # a dismissal. Keep that version independent of the last identified row.
    confirmed_schedules = account_data.setdefault("confirmed_alarm_schedules", {})
    unverified_ids = account_data.setdefault("unverified_alarm_ids", {})
    # A dismissal can arrive before a usable schedule, even without an edit.
    pending_schedules = account_data.setdefault("pending_dismissal_schedules", {})

    replacements = account_data.setdefault("alarm_replacements", {})
    omitted = account_data.setdefault("omitted_alarm_keys", set())

    # Keep the latest confirming request, independent of response order,
    # partial omissions and optimistic local OFF copies.
    confirmations = account_data.setdefault("alarm_confirmations", {})
    uncertain_reads = account_data.setdefault("alarm_uncertainty_reads", {})

    def mark_uncertain(key, read_id):
        uncertain_reads[key] = max(uncertain_reads.get(key, 0), read_id)

    def note_identity(key, read_id):
        confirmations[key] = max(confirmations.get(key, 0), read_id)

    def confirm_identity(key, record, read_id):
        """Require identified evidence at least as recent as the last ID-less row."""
        marker = unverified_ids.get(key)
        if read_id < uncertain_reads.get(key, 0):
            return
        if not valid_alarm_id(record.get("id")) or key in replacements:
            return
        if not marker or marker[0] != record.get("id"):
            note_identity(key, read_id)
            return
        if marker[1] is not None:
            try:
                if int(record.get("version")) < marker[1]:
                    return
            except (TypeError, ValueError, OverflowError):
                return
        note_identity(key, read_id)
        unverified_ids.pop(key)
        omitted.discard(key)

    def confirmed_snapshot(key, record, previous, read_id):
        """Keep older schedule data out of both notification paths."""
        floor = confirmed_schedules.get(key)
        marker = unverified_ids.get(key)
        if marker and marker[0] == record.get("id") and marker[1] is not None:
            try:
                stale = int(record.get("version")) < marker[1]
            except (TypeError, ValueError, OverflowError):
                return previous
            # A confirmed schedule can still have a pending pre-disable
            # dismissal. Only that path can consume older event evidence.
            if stale and (floor != marker or previous.get("status") != "OFF"):
                return previous
        if not floor or floor[0] != record.get("id") or floor[0] != previous.get("id"):
            return None
        try:
            version = int(record.get("version"))
            if version > floor[1]:
                return None
            if previous.get("version") is not None and version < int(
                previous["version"]
            ):
                return previous
        except (TypeError, ValueError, OverflowError):
            return previous
        baseline = prior_alarm(key, previous)
        if (
            baseline is not previous
            and record.get("type") == baseline.get("type")
            and alarm_just_dismissed(
                record, baseline.get("status"), baseline.get("version")
            )
        ):
            updated = alarm_record(record, baseline)
            if updated:
                note_identity(key, read_id)
                account_data["alarm_before_disable"].pop(key, None)
                async_dispatcher_send(
                    hass,
                    f"{DOMAIN}_{hide_email(email)}"[:32],
                    {"alarm_dismissed": (key[0], record["id"])},
                )
                hass.bus.async_fire(
                    "alexa_media_alarm_dismissal_event",
                    event_data={"device": {"id": key[0]}, "event": updated},
                )
        if (
            version == floor[1]
            and record.get("status") == previous.get("status")
            and record.get("type") == previous.get("type")
            and usable_schedule(record) is not None
            and valid_alarm_clock(record.get("originalTime"))
            and key not in account_data.get("alarm_updates", set())
        ):
            try:
                date.fromisoformat(record["originalDate"])
                if alarm_schedule(record) == alarm_schedule(previous):
                    # An identified read can now satisfy the next edit preflight.
                    confirm_identity(key, record, read_id)
                    return {**previous, **record, "date_time": usable_schedule(record)}
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        return previous

    def observed_schedule(previous, record, when):
        """Apply the reported schedule and media without changing identity."""
        observed = {**previous, **record, "id": previous["id"], "date_time": when}
        # A one-off may omit both recurrence fields entirely.
        for field in ("recurringPattern", "rRuleData"):
            observed[field] = record.get(field)
        return observed

    def consume_dismissal(key, previous, record, when, schedule, baseline, read_id):
        """Keep event evidence separate from accepting the provider schedule."""
        if (
            valid_alarm_id(record.get("id"))
            and record["id"] == previous.get("id")
            and record.get("type") == previous.get("type")
        ):
            # A dismissal confirms identity even without a usable clock.
            # Do not settle the schedule or clear other command guards.
            note_identity(key, read_id)
        version = record["version"]
        pending_schedules[key] = (
            previous.get("id"),
            int(version),
            record["status"],
            schedule,
        )
        hold = previous.get("status") == "OFF"
        floor = confirmed_schedules.get(key)
        if (baseline is not previous and not hold) or (
            floor
            and floor[0] == previous.get("id")
            and floor[1] + 1 == int(version)
            and str(floor[1]) != str(previous.get("version"))
        ):
            async_dispatcher_send(
                hass,
                f"{DOMAIN}_{hide_email(email)}"[:32],
                {"alarm_dismissed": (key[0], previous.get("id"))},
            )
        if hold:
            account_data.setdefault("dismissed_while_off", {})[key] = (
                previous.get("id"),
                version,
            )
        account_data.get("alarm_before_disable", {}).pop(key, None)
        hass.bus.async_fire(
            "alexa_media_alarm_dismissal_event",
            event_data={
                "device": {"id": key[0]},
                "event": {**record, "date_time": when},
            },
        )
        return {
            **previous,
            "version": version,
            "status": "OFF" if hold else record["status"],
        }

    def incomplete_dismissal(key, record, previous, read_id):
        """Keep an identified dismissal even when the schedule is missing."""
        if (
            not previous
            or record.get("id") != previous.get("id")
            or record.get("type") != previous.get("type")
            or not valid_recurrence(record)
            or usable_schedule(record) is not None
        ):
            return None
        baseline = prior_alarm(key, previous)
        prior = baseline.get("version")
        floor = confirmed_schedules.get(key)
        if floor and floor[0] == previous.get("id"):
            try:
                prior = max(int(prior), floor[1])
            except (TypeError, ValueError, OverflowError):
                prior = floor[1]
        if not alarm_just_dismissed(record, baseline.get("status"), prior):
            return None
        marker = unverified_ids.get(key)
        if marker and marker[1] is not None and int(record["version"]) < marker[1]:
            return None
        return consume_dismissal(key, previous, record, None, None, baseline, read_id)

    def index_observation(
        key, record, previous, corrections, read_id, *, confirm=False, full=False
    ):
        """Use fresh index observations without guessing a replacement identity."""
        floor = confirmed_schedules.get(key)
        try:
            version = int(record.get("version"))
        except (TypeError, ValueError, OverflowError):
            version = None
        # Rejecting an old or different schedule does not prove that the
        # remembered ID still owns this index. Keep the highest observation.
        marker = unverified_ids.get(key)
        if marker and marker[0] == previous["id"] and marker[1] is not None:
            if version is None or version < marker[1]:
                return previous
        mark_uncertain(key, read_id)
        unverified_ids[key] = (previous["id"], version)
        if record.get("status") not in ("OFF", "ON", "SNOOZED") or record.get(
            "type"
        ) != previous.get("type"):
            return previous
        try:
            prior = (
                int(previous["version"])
                if previous.get("version") is not None
                else None
            )
            identified_version = prior
            if floor and floor[0] == previous.get("id"):
                prior = max(prior, floor[1]) if prior is not None else floor[1]
            if prior is not None and (version is None or version < prior):
                return previous
        except (TypeError, ValueError, OverflowError):
            return previous
        off = record["status"] == "OFF"
        if off and previous.get("status") in ("ON", "SNOOZED"):
            account_data.setdefault("alarm_before_disable", {}).setdefault(
                key, previous
            )
        retained = {**previous, "status": "OFF"} if off else previous
        expected = account_data.get("expected_alarm_schedules", {}).get(key)
        when = usable_schedule(record)
        if version is None or not valid_recurrence(record):
            return retained
        schedule = None
        if when is not None and valid_alarm_clock(record.get("originalTime")):
            try:
                date.fromisoformat(record["originalDate"])
                schedule = alarm_schedule(record)
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        try:
            # A dismissed one-off turns OFF. A recurring alarm can stay ON.
            # Publish the provider row without claiming it included an ID.
            one_off_stopped = (
                off
                and not previous.get("recurringPattern")
                and not record.get("recurringPattern")
                and not alarm_days(previous)
                and not alarm_days(record)
            )
            recurring = record.get("recurringPattern") == "P1M" or alarm_days(record)
            # A sparse OFF can precede the complete row at the same version.
            baseline = (
                prior_alarm(key, previous) if one_off_stopped or expected else previous
            )
            dismissed = (
                one_off_stopped or (record["status"] == "ON" and recurring)
            ) and alarm_just_dismissed(record, baseline.get("status"), prior)
            if version == prior and not (
                full
                and (
                    pending_schedules.get(key)
                    in (
                        (previous["id"], version, record["status"], schedule),
                        (previous["id"], version, record["status"], None),
                    )
                    or (
                        expected
                        and record["status"] == "ON"
                        and schedule == alarm_schedule(previous)
                        and (expected.observed_on or previous.get("status") == "ON")
                    )
                )
            ):
                return retained
            if dismissed and (
                schedule is None
                or (not full and not off)
                or (expected and expected.alarm_id == previous["id"])
            ):
                return consume_dismissal(
                    key, previous, record, when, schedule, baseline, read_id
                )
            if not confirm or schedule is None:
                return retained
            if (
                account_data.get("dismissed_while_off", {}).get(key)
                == (previous.get("id"), record.get("version"))
                and not off
            ):
                return retained
            if expected and not off:
                if (
                    not full
                    or record["status"] != "ON"
                    or expected.alarm_id != previous.get("id")
                    or key in account_data.get("alarm_writes", {})
                ):
                    return retained
                active = {**record, "id": previous["id"]}
                if expected.hold_off(active, read_id):
                    return retained
                settle_alarm_edit(key, active)
                if key in account_data.get("unsettled_edits", set()):
                    # Publish a confirmed activation while the original schedule
                    # still awaits reversion confirmation. Recheck the same ON
                    # version on later full reads until the edit settles.
                    return observed_schedule(previous, record, when)
                expected = None
            if not expected:
                # A complete dismissal can race a standalone write. Consume
                # its version now even if a later read skips that revision.
                if (
                    (not off and not full)
                    or (
                        key in account_data.get("alarm_writes", {})
                        and not (full and dismissed)
                    )
                    or key in account_data.get("unsettled_edits", set())
                ):
                    return retained
                pending_schedules.pop(key, None)
                observed = observed_schedule(previous, record, when)
                confirmed_schedules[key] = (previous["id"], version)
                if dismissed:
                    account_data.get("alarm_before_disable", {}).pop(key, None)
                    if prior != identified_version:
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[:32],
                            {"alarm_dismissed": (key[0], previous["id"])},
                        )
                    hass.bus.async_fire(
                        "alexa_media_alarm_dismissal_event",
                        event_data={
                            "device": {"id": key[0]},
                            "event": {**record, "date_time": when},
                        },
                    )
                    return observed
                if previous.get("status") in ("ON", "SNOOZED"):
                    account_data.setdefault("alarm_before_disable", {}).setdefault(
                        key, previous
                    )
                if off or key in account_data.get("alarm_before_disable", {}):
                    observed["version"] = previous.get("version")
                return observed
            if not off or expected.alarm_id != previous.get("id"):
                return retained
            # Duplicate rows from one response are not independent evidence.
            if key in corrections:
                return retained
            corrections.add(key)
            if expected.compensating_enable:
                # A user can correct the schedule in Alexa after a cancelled
                # enable. Require repeated OFF evidence past the recovery window.
                if schedule != alarm_schedule(previous):
                    repeated = expected.observed_correction == schedule
                    expected.observed_correction = schedule
                    if not repeated or expected.restored_at is None:
                        return retained
                else:
                    expected.observed_correction = None
            # After a lost response the user may have corrected the alarm
            # in Alexa. Let the usual settlement rule accept that schedule.
            elif not expected.accepts_index_schedule(schedule):
                return retained
        except (KeyError, TypeError, ValueError, AttributeError):
            return retained
        evidence = {**record, "id": previous["id"]}
        expected.hold_off(evidence, read_id)
        settle_alarm_edit(key, evidence)
        if key in account_data.get("unsettled_edits", set()):
            return retained
        pending_schedules.pop(key, None)
        confirmed_schedules[key] = (previous["id"], version)
        observed = observed_schedule(previous, record, when)
        observed["version"] = previous.get("version")
        return observed

    def publish_alarm(serial, index, alarms, updated):
        """Notify listeners of an individual alarm change."""
        # A new snapshot identity invalidates older periodic reads.
        snapshot = account_data["notifications"]
        account_data["notifications"] = {
            **snapshot,
            serial: {**snapshot[serial], "Alarm": {**alarms, index: updated}},
        }
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(login_obj.email)}"[:32],
            {
                "alarm_changed": (serial, index),
                "notification_update": {"dopplerId": {"deviceSerialNumber": serial}},
            },
        )

    def alarm_revision(row):
        """Group only rows referring to the same slot, identity and revision."""
        if not isinstance(row, dict) or row.get("type") not in ("Alarm", "MusicAlarm"):
            return None
        key = row.get("deviceSerialNumber"), row.get("notificationIndex")
        if not all(isinstance(part, str) and part for part in key):
            return None
        try:
            version = int(row.get("version"))
        except (TypeError, ValueError, OverflowError):
            return None
        identity = row.get("id")
        return key, identity if valid_alarm_id(identity) else None, version

    def distinct_notifications(records):
        """Choose the best evidence for each revision after checking all IDs."""
        rows = []
        revisions = {}
        for row in records:
            revision = alarm_revision(row)
            if revision is None:
                rows.append(row)
                continue
            if revision not in revisions:
                revisions[revision] = len(rows)
                rows.append(row)
                continue
            # A repeated dismissal cannot emit a second event. Keep a usable
            # schedule over an incomplete copy, and an explicit cancellation
            # over a simultaneous activation of the same revision.
            slot = revisions[revision]
            prior = rows[slot]
            if row.get("status") not in ("ON", "OFF", "SNOOZED"):
                continue
            if prior.get("status") not in ("ON", "OFF", "SNOOZED"):
                rows[slot] = row
                continue
            if usable_schedule(prior) is None and usable_schedule(row) is not None:
                rows[slot] = row
            if "OFF" in (prior.get("status"), row.get("status")):
                rows[slot] = {**rows[slot], "status": "OFF"}
        return rows

    def conflicting_slots(records):
        """Detect ambiguous slots before any row changes their identity."""
        seen = {}
        conflicts = set()
        for row in records:
            if not isinstance(row, dict) or row.get("type") not in (
                "Alarm",
                "MusicAlarm",
            ):
                continue
            key = row.get("deviceSerialNumber"), row.get("notificationIndex")
            if not all(isinstance(part, str) and part for part in key):
                continue
            if deleted_alarm(key[0], row):
                continue
            identity = row.get("id")
            if not valid_alarm_id(identity):
                identity = None
            if seen.setdefault(key, identity) != identity:
                conflicts.add(key)
        return conflicts

    def guard_alarm_replacements(records, snapshot, read_id):
        """A conflicting ID invalidates a write even on a superseded read."""
        conflicts = conflicting_slots(records)
        for record in records:
            if not isinstance(record, dict) or record.get("notificationIndex") is None:
                continue
            serial = record.get("deviceSerialNumber")
            index = record.get("notificationIndex")
            if (
                not isinstance(serial, str)
                or not serial
                or not isinstance(index, str)
                or not index
                or record.get("type") not in ("Alarm", "MusicAlarm")
                or deleted_alarm(serial, record)
            ):
                continue
            alarms = safe_get(account_data, ["notifications", serial, "Alarm"], {})
            previous = alarms.get(index, {})
            key = (serial, index)
            original = safe_get(snapshot or {}, [serial, "Alarm", index], {})
            if not previous or confirmations.get(key, 0) > read_id:
                continue
            if key not in confirmations and original.get("id") != previous.get("id"):
                # Fall back to the snapshot only without ordered provider evidence.
                continue
            if key in conflicts or (
                valid_alarm_id(record.get("id")) and record["id"] != previous.get("id")
            ):
                operation = account_data.get("alarm_writes", {}).get(key)
                if operation:
                    operation["replaced"] = True
                account_data.get("reported_alarm_keys", set()).discard(key)
                if valid_alarm_id(record.get("id")):
                    was_verified = key not in unverified_ids
                    record_replacement(key, previous, record)
                    if was_verified:
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(login_obj.email)}"[:32],
                            {"alarm_changed": key, "unconfirmed": True},
                        )

    def publish_cancellations(records, excluded, *, preflight=False, read_id=None):
        """Publish cancellations and dismissals for unaffected alarms."""
        if "*" in excluded or not isinstance(records, list):
            return
        if read_id is None:
            read_id = next_alarm_read(account_data)
        corrections = set()
        conflicts = conflicting_slots(records)
        for record in distinct_notifications(records):
            if not isinstance(record, dict) or record.get("notificationIndex") is None:
                continue
            serial = record.get("deviceSerialNumber")
            index = record.get("notificationIndex")
            if (
                not isinstance(serial, str)
                or not serial
                or not isinstance(index, str)
                or not index
                or record.get("type") not in ("Alarm", "MusicAlarm")
                or deleted_alarm(serial, record)
            ):
                continue
            alarms = safe_get(account_data, ["notifications", serial, "Alarm"], {})
            previous = alarms.get(index, {})
            key = (serial, index)
            operation = account_data.get("alarm_writes", {}).get(key)
            if key in conflicts or (
                previous
                and valid_alarm_id(record.get("id"))
                and record["id"] != previous.get("id")
            ):
                continue
            if key in replacements:
                continue
            if record.get("status") not in ("OFF", "ON"):
                continue
            if (
                preflight
                and key in omitted
                and read_id >= uncertain_reads.get(key, 0)
                and key not in excluded
                and not operation
                and previous
                and not deleted_alarm(serial, previous)
                and record.get("type") == previous.get("type")
                and usable_schedule(record) is not None
            ):
                # A fresh preflight confirms the position only. Keep the
                # stricter identity and schedule guards for other commands.
                try:
                    version = int(record.get("version"))
                    prior = int(previous["version"])
                    floor = unverified_ids.get(key, (None, None))[1]
                    if version > prior and (floor is None or version >= floor):
                        account_data["reported_alarm_keys"].add(key)
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
            was_unverified = key in unverified_ids
            if key in excluded and not (
                previous.get("status") == "OFF"
                and prior_alarm(key, previous) is not previous
                and valid_alarm_id(record.get("id"))
                and record["id"] == previous.get("id")
            ):
                continue
            if (
                key in excluded
                or serial in excluded
                or key in account_data.get("alarm_updates", set())
            ):
                # A sibling write can invalidate the whole Echo's snapshot.
                # Preserve a single dismissal on an unchanged alarm without
                # adopting the superseded schedule or clearing edit guards.
                if not valid_recurrence(record):
                    continue
                baseline = prior_alarm(key, previous)
                when = usable_schedule(record)
                marker = unverified_ids.get(key)
                floor = confirmed_schedules.get(key)
                try:
                    version = int(record.get("version"))
                    prior = int(baseline.get("version"))
                    if floor and floor[0] == previous.get("id"):
                        prior = max(prior, floor[1])
                except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                    continue
                if (
                    not previous
                    or record.get("type") != previous.get("type")
                    or deleted_alarm(serial, previous)
                    or (marker and marker[1] is not None and version < marker[1])
                    or (
                        valid_alarm_id(record.get("id"))
                        and record["id"] != previous.get("id")
                    )
                    or not alarm_just_dismissed(record, baseline.get("status"), prior)
                    or (
                        record["status"] == "OFF"
                        and (previous.get("recurringPattern") or alarm_days(previous))
                    )
                    or (
                        record["status"] == "ON"
                        and not (
                            alarm_days(record)
                            or record.get("recurringPattern") == "P1M"
                        )
                    )
                ):
                    continue
                if not valid_alarm_id(record.get("id")) and valid_alarm_id(
                    previous.get("id")
                ):
                    mark_uncertain(key, read_id)
                    unverified_ids[key] = (previous["id"], version)
                try:
                    schedule = alarm_schedule(record)
                except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                    schedule = None
                updated = consume_dismissal(
                    key, previous, record, when, schedule, baseline, read_id
                )
                publish_alarm(serial, index, alarms, updated)
                continue
            if valid_alarm_id(previous.get("id")) and not valid_alarm_id(
                record.get("id")
            ):
                if not deleted_alarm(serial, previous):
                    updated = index_observation(
                        (serial, index),
                        record,
                        previous,
                        corrections,
                        read_id,
                        confirm=True,
                    )
                    if updated != previous or was_unverified != (key in unverified_ids):
                        publish_alarm(serial, index, alarms, updated)
                continue
            retained = confirmed_snapshot((serial, index), record, previous, read_id)
            if retained is not None:
                if retained != previous or was_unverified != (key in unverified_ids):
                    publish_alarm(serial, index, alarms, retained)
                continue
            incomplete = incomplete_dismissal(key, record, previous, read_id)
            if incomplete is not None:
                publish_alarm(serial, index, alarms, incomplete)
                continue
            current = prior_alarm((serial, index), previous)
            if (
                current
                and record.get("type") in ("Alarm", "MusicAlarm")
                and current.get("id") == record.get("id")
                and current.get("type") == record.get("type")
            ):
                active = current.get("status") in ("ON", "SNOOZED")
                if not active:
                    continue
                if (
                    operation
                    and operation.get("deleted")
                    and operation.get("deleted_id") == record.get("id")
                ):
                    continue
                previous_version = current.get("version")
                if previous_version is not None:
                    try:
                        if int(record.get("version")) <= int(previous_version):
                            continue
                    except (ValueError, TypeError, OverflowError):
                        continue
                updated = alarm_record(record, current)
                if updated is None:
                    continue
                complete = usable_schedule(record) is not None
                expectation = account_data.get("expected_alarm_schedules", {}).get(
                    (serial, index)
                )
                dismissed = active and alarm_just_dismissed(
                    updated, current.get("status"), previous_version
                )
                if (
                    complete
                    and read_id >= uncertain_reads.get(key, 0)
                    and expectation
                    and expectation.hold_off(updated, read_id)
                    and not dismissed
                ):
                    continue
                if dismissed:
                    hass.bus.async_fire(
                        "alexa_media_alarm_dismissal_event",
                        event_data={"device": {"id": serial}, "event": updated},
                    )
                    if current is not alarms.get(index):
                        updated = {**updated, "status": "OFF"}
                        account_data.setdefault("dismissed_while_off", {})[
                            (serial, index)
                        ] = (updated.get("id"), updated.get("version"))
                elif record.get("status") != "OFF":
                    continue
                account_data.get("alarm_before_disable", {}).pop((serial, index), None)
                if complete and read_id >= uncertain_reads.get(key, 0):
                    confirm_identity(key, record, read_id)
                    settle_alarm_edit((serial, index), updated)
                publish_alarm(serial, index, alarms, updated)

    def valid_notification_time(row, timestamp):
        kind = row["type"]
        if kind not in ("Timer", "Reminder") or row.get("deviceSerialNumber") is None:
            return True
        value = row.get("remainingTime" if kind == "Timer" else "alarmTime")
        if type(value) not in (int, float):
            return False
        try:
            if kind == "Timer":
                dt.as_local(timestamp + timedelta(milliseconds=value))
            else:
                dt.as_local(datetime.fromtimestamp(value / 1000, tz=dt.UTC))
        except (OverflowError, OSError, ValueError):
            return False
        return True

    notification_reads = account_data.setdefault("notification_reads", [])
    # Each pending Echo can have no affected alarms (timer/reminder),
    # individual local writes, or an unscoped push affecting all its alarms.
    alarm_scopes = account_data.setdefault("pending_alarm_scopes", {})

    def pending_alarms():
        return {
            key
            for serial in account_data["notifications_pending"]
            for key in alarm_scopes.get(serial, {serial})
        }

    async def read_notifications(login):
        """Track pushes that can invalidate timers and reminders during this read."""
        deadlines = set()
        alarms = pending_alarms()
        read = (deadlines, alarms)
        notification_reads.append(read)
        try:
            return await AlexaAPI.get_notifications(login), deadlines, alarms
        finally:
            notification_reads[:] = [
                item for item in notification_reads if item is not read
            ]

    def publish_unaffected_notifications(records, snapshot, excluded):
        """Keep confirmed deadlines unless a concurrent push superseded them."""
        current = account_data.get("notifications")
        if (
            current is None
            or not isinstance(records, list)
            or "*" in excluded
            or current.get("process_timestamp")
            is not (snapshot or {}).get("process_timestamp")
        ):
            return
        timestamp = dt.utcnow()
        # A complete response with no remaining rows also cancels the last
        # timer or reminder. Only replace groups that this read can confirm.
        groups = {
            (serial, kind): {}
            for serial, device in (snapshot or {}).items()
            if isinstance(device, dict) and serial not in excluded
            for kind in ("Timer", "Reminder")
            if device.get(kind)
        }
        invalid = set()
        for row in records:
            # An unclassifiable row could be a missing member of any group.
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("type"), str)
                or not row["type"]
            ):
                return
            serial, kind = row.get("deviceSerialNumber"), row["type"]
            if kind not in ("Timer", "Reminder") or serial is None:
                continue
            if not isinstance(serial, str) or not serial:
                return
            if serial in excluded:
                continue
            key = serial, kind
            index = row.get("notificationIndex")
            if (
                not isinstance(index, str)
                or not index
                or not valid_notification_time(row, timestamp)
                or not valid_recurrence(row)
            ):
                invalid.add(key)
                continue
            groups.setdefault(key, {})[index] = row
        changed = {}
        for (serial, kind), rows in groups.items():
            previous = (snapshot or {}).get(serial, {})
            device = current.get(serial, {})
            if (
                (serial, kind) in invalid
                or (serial, kind) in excluded
                or ("*", kind) in excluded
                or previous.get(kind) is not device.get(kind)
            ):
                continue
            updated = changed.setdefault(serial, dict(device))
            updated[kind] = rows
            if kind == "Timer":
                updated["timer_timestamp"] = timestamp
        if changed:
            # Do not invalidate the newer alarm read that superseded this one.
            current.update(changed)
            for serial in changed:
                async_dispatcher_send(
                    hass,
                    f"{DOMAIN}_{hide_email(login_obj.email)}"[:32],
                    {
                        "notification_update": {
                            "dopplerId": {"deviceSerialNumber": serial}
                        }
                    },
                )

    def record_replacement(key, previous, record):
        """Revoke both identity and index eligibility until a full read."""
        confirmed_schedules.pop(key, None)
        marker = unverified_ids.get(key)
        floor = marker[1] if marker else None
        try:
            prior = int(previous.get("version"))
            floor = max(floor, prior) if floor is not None else prior
        except (ValueError, TypeError, OverflowError):
            pass
        versions = replacements.setdefault(key, {})
        new_identity = record["id"] not in versions
        observed = versions.pop(record["id"], None)
        last_observed = observed
        try:
            version = int(record.get("version"))
            observed = max(observed, version) if observed is not None else version
        except (ValueError, TypeError, OverflowError):
            pass
        if notification_reads and (new_identity or observed != last_observed):
            # Also hand off a final, invalidated read. Repeated evidence
            # for the same replacement must not keep restarting the worker.
            account_data["alarm_replacement_generation"] = (
                account_data.get("alarm_replacement_generation", 0) + 1
            )
        versions[record["id"]] = observed
        if len(versions) > 128:
            versions.pop(next(iter(versions)))
        unverified_ids[key] = (previous.get("id"), floor)

    @_catch_login_errors
    async def process_notifications(
        login_obj, raw_notifications=None, *, read_id=None
    ) -> bool:
        """Process raw notifications json.

        Returns True if notifications were updated, False if we skipped
        (e.g. due to cooldown or alexapy returned None).
        """
        email: str = login_obj.email
        account_dict = account_data

        periodic = raw_notifications is None
        if periodic:
            now = time.time()
            last = account_dict.get("last_notif_poll", 0.0)
            delta = now - last

            if delta < NOTIFICATION_COOLDOWN:
                _LOGGER.debug(
                    "%s: Skipping get_notifications; last poll %.1fs ago "
                    "(cooldown %ss).",
                    hide_email(email),
                    delta,
                    NOTIFICATION_COOLDOWN,
                )
                return False

            # Even a failed refresh invalidates older in-flight reads.
            generation = account_dict.get("notifications_generation", 0)
            replacements_at_start = account_dict.get("alarm_replacement_generation", 0)
            snapshot = account_dict.get("notifications")

            def superseded() -> bool:
                """Prefer a running or completed worker refresh."""
                worker = account_dict.get("notifications_refresh_task")
                return (
                    generation != account_dict.get("notifications_generation", 0)
                    or replacements_at_start
                    != account_dict.get("alarm_replacement_generation", 0)
                    or account_dict.get("notifications") is not snapshot
                    or (worker is not None and not worker.done())
                )

            account_dict["last_notif_poll"] = now

            # Small delay to let Alexa settle if we're polling explicitly
            await asyncio.sleep(4)
            if superseded():
                if account_dict.get("last_notif_poll") == now:
                    account_dict["last_notif_poll"] = last
                return False
            deadlines = dict(snapshot or {})
            read_id = next_alarm_read(account_data)
            raw_notifications, changed_devices, alarm_changes = (
                await read_notifications(login_obj)
            )
            if raw_notifications is None:
                return False
            if superseded():
                if isinstance(raw_notifications, list):
                    guard_alarm_replacements(raw_notifications, snapshot, read_id)
                publish_unaffected_notifications(
                    raw_notifications, deadlines, changed_devices
                )
                publish_cancellations(
                    raw_notifications,
                    changed_alarms(snapshot) | alarm_changes,
                    read_id=read_id,
                )
                return False

        previous = account_dict.get("notifications", {})
        notifications = {"process_timestamp": dt.utcnow()}
        # Keep only alarms currently being written at their last settled value.
        # The post-write refresh will reconcile them, including after a timeout.
        protected = account_dict.get("alarm_updates", set())
        rejected = set()
        for serial, index in protected:
            prior = safe_get(previous, [serial, "Alarm", index])
            operation = account_dict.get("alarm_writes", {}).get((serial, index), {})
            if (
                prior
                and not operation.get("deleted")
                and not deleted_alarm(serial, prior)
            ):
                notifications.setdefault(serial, {}).setdefault("Alarm", {})[
                    index
                ] = prior

        partial = False
        invalid = {}
        reported = set()
        if raw_notifications is not None:
            if not isinstance(raw_notifications, list):
                if periodic:
                    account_dict["last_notif_poll"] = last
                return False
            # Reconcile every usable row through the same path. A damaged
            # alarm list cannot prove that an omitted alarm was deleted.
            rows = []
            conflicts = conflicting_slots(raw_notifications)
            unknown = False
            for row in distinct_notifications(raw_notifications):
                if (
                    not isinstance(row, dict)
                    or not isinstance(row.get("type"), str)
                    or not row["type"]
                ):
                    unknown = partial = True
                    continue
                kind = row["type"]
                serial, index = row.get("deviceSerialNumber"), row.get(
                    "notificationIndex"
                )
                if not isinstance(serial, str) or not serial:
                    if kind in ("Alarm", "MusicAlarm"):
                        partial = True
                    elif serial is not None:
                        unknown = True
                    continue
                if kind in ("Alarm", "MusicAlarm") and deleted_alarm(serial, row):
                    continue
                # A missing status invalidates the schedule, not the ID.
                alarm_slot = (
                    kind in ("Alarm", "MusicAlarm") and isinstance(index, str) and index
                )
                cached = (
                    safe_get(previous, [serial, "Alarm", index], {})
                    if alarm_slot
                    else {}
                )
                if alarm_slot and (
                    (serial, index) in conflicts
                    or (
                        cached
                        and row.get("status") not in ("ON", "OFF", "SNOOZED")
                        and valid_alarm_id(row.get("id"))
                        and cached.get("id") != row["id"]
                    )
                ):
                    partial = True
                    key = (serial, index)
                    operation = account_dict.get("alarm_writes", {}).get(key)
                    if operation:
                        operation["replaced"] = True
                    if valid_alarm_id(row.get("id")):
                        record_replacement(key, cached, row)
                    continue
                if (
                    not isinstance(index, str)
                    or not index
                    or (
                        kind in ("Alarm", "MusicAlarm")
                        and row.get("status") not in ("ON", "OFF", "SNOOZED")
                    )
                    or (kind == "Reminder" and not valid_recurrence(row))
                    or not valid_notification_time(
                        row, notifications["process_timestamp"]
                    )
                ):
                    if kind in ("Alarm", "MusicAlarm"):
                        partial = True
                    else:
                        invalid.setdefault(serial, set()).add(kind)
                    continue
                rows.append(row)
                if kind in ("Alarm", "MusicAlarm"):
                    reported.add((serial, index))
            if partial:
                for serial, device in previous.items():
                    if not isinstance(device, dict):
                        continue
                    alarms = device.get("Alarm", {})
                    if alarms:
                        retained = notifications.setdefault(serial, {}).setdefault(
                            "Alarm", {}
                        )
                        for index, alarm in alarms.items():
                            if (serial, index) not in reported and not deleted_alarm(
                                serial, alarm
                            ):
                                retained[index] = alarm
                                key = (serial, index)
                                rejected.add(key)
                                mark_uncertain(key, read_id)
                                omitted.add(key)
                                unverified_ids.setdefault(key, (alarm.get("id"), None))
            # A protected snapshot preserves the display during a write.
            # An accepted full list is independent evidence of disappearance.
            writes = account_dict.get("alarm_writes", {})
            if writes and not partial:
                for missing in writes.keys() - reported:
                    writes[missing]["missing"] = True
                    if missing in protected:
                        serial, index = missing
                        cached = safe_get(previous, [serial, "Alarm", index], {})
                        if valid_alarm_id(cached.get("id")):
                            mark_uncertain(missing, read_id)
                            unverified_ids.setdefault(missing, (cached["id"], None))
            corrections = set()
            for notification in rows:
                n_dev_id = notification["deviceSerialNumber"]
                n_type = notification["type"]
                if n_type == "MusicAlarm":
                    n_type = "Alarm"
                n_id = notification["notificationIndex"]
                if n_type == "Alarm":
                    previous_alarm = safe_get(previous, [n_dev_id, "Alarm", n_id], {})
                    key = (n_dev_id, n_id)
                    if (
                        partial
                        and (
                            unknown
                            or key in writes
                            or usable_schedule(notification) is None
                        )
                        and previous_alarm
                        and valid_alarm_id(notification.get("id"))
                        and notification["id"] != previous_alarm.get("id")
                    ):
                        operation = account_dict.get("alarm_writes", {}).get(key)
                        if operation:
                            operation["replaced"] = True
                        record_replacement(key, previous_alarm, notification)
                        if not deleted_alarm(n_dev_id, previous_alarm):
                            notifications.setdefault(n_dev_id, {}).setdefault(
                                "Alarm", {}
                            )[n_id] = previous_alarm
                        rejected.add(key)
                        continue
                    if key in replacements:
                        versions = replacements[key]
                        identity = notification.get("id")
                        floor = unverified_ids.get(key, (None, None))[1]
                        try:
                            version = int(notification.get("version"))
                        except (TypeError, ValueError, OverflowError):
                            version = None
                        stale = not valid_alarm_id(identity)
                        if not stale:
                            observed = versions.get(identity)
                            # Match the newest sighting and advance past the
                            # cached predecessor, even if both IDs were seen.
                            stale = (
                                observed is not None
                                and (version is None or version < observed)
                            ) or (
                                identity == previous_alarm.get("id")
                                and (
                                    floor is None
                                    or version is None
                                    or version <= floor
                                    or key in protected
                                )
                            )
                        if stale or usable_schedule(notification) is None:
                            rejected.add(key)
                            if previous_alarm and not deleted_alarm(
                                n_dev_id, previous_alarm
                            ):
                                notifications.setdefault(n_dev_id, {}).setdefault(
                                    "Alarm", {}
                                )[n_id] = previous_alarm
                            continue
                        replacements.pop(key)
                    if not valid_alarm_id(notification.get("id")):
                        # An incomplete identity is not evidence of replacement.
                        if valid_alarm_id(previous_alarm.get("id")):
                            rejected.add(key)
                            if not deleted_alarm(n_dev_id, previous_alarm):
                                notifications.setdefault(n_dev_id, {}).setdefault(
                                    "Alarm", {}
                                )[n_id] = index_observation(
                                    key,
                                    notification,
                                    previous_alarm,
                                    corrections,
                                    read_id,
                                    confirm=key not in protected,
                                    full=True,
                                )
                            continue
                        notification = {**notification, "id": None}
                    operation = account_dict.get("alarm_writes", {}).get(key, {})
                    if operation.get("deleted") and operation.get(
                        "deleted_id"
                    ) == notification.get("id"):
                        continue
                    if previous_alarm and previous_alarm.get("id") != notification.get(
                        "id"
                    ):
                        if operation:
                            operation["replaced"] = True
                        previous_alarm = {}
                        notifications.get(n_dev_id, {}).get("Alarm", {}).pop(n_id, None)
                    retained = confirmed_snapshot(
                        key, notification, previous_alarm, read_id
                    )
                    if retained is not None:
                        rejected.add(key)
                        notifications.setdefault(n_dev_id, {}).setdefault("Alarm", {})[
                            n_id
                        ] = retained
                        continue
                    incomplete = incomplete_dismissal(
                        key, notification, previous_alarm, read_id
                    )
                    if incomplete is not None:
                        rejected.add(key)
                        notifications.setdefault(n_dev_id, {}).setdefault("Alarm", {})[
                            n_id
                        ] = incomplete
                        continue
                    updated = alarm_record(notification, previous_alarm)
                    if usable_schedule(notification) is None:
                        rejected.add(key)
                    if updated is None:
                        if previous_alarm:
                            notifications.setdefault(n_dev_id, {}).setdefault(
                                "Alarm", {}
                            )[n_id] = previous_alarm
                        continue
                    observed_alarm = notification = updated
                    held = account_dict.get("dismissed_while_off", {}).get(key)
                    if held and held == (
                        notification.get("id"),
                        notification.get("version"),
                    ):
                        if key not in protected and key not in rejected:
                            confirm_identity(key, notification, read_id)
                        if notification.get("status") != "OFF":
                            notification = {**notification, "status": "OFF"}
                            rejected.add(key)
                        else:
                            # A real OFF can confirm the schedule at this version.
                            held = None
                    baseline = prior_alarm(key, previous_alarm)
                    if (
                        baseline
                        and baseline.get("id") == notification.get("id")
                        and baseline.get("version") is not None
                    ):
                        try:
                            delta = int(notification.get("version")) - int(
                                baseline["version"]
                            )
                        except (TypeError, ValueError, OverflowError):
                            delta = None
                        if (delta is not None and delta < 0) or (
                            (
                                baseline is not previous_alarm
                                or (held and held[0] == notification.get("id"))
                            )
                            and delta in (0, None)
                        ):
                            rejected.add(key)
                            notification = previous_alarm
                    expectation = account_dict.get("expected_alarm_schedules", {}).get(
                        key
                    )
                    if key not in protected and key not in rejected:
                        confirm_identity(key, notification, read_id)
                    elif (
                        key in protected
                        and key not in rejected
                        and previous_alarm
                        and notification.get("id") == previous_alarm.get("id")
                        and valid_alarm_id(notification.get("id"))
                    ):
                        note_identity(key, read_id)
                    if (
                        key not in protected
                        and key not in rejected
                        and expectation
                        and expectation.hold_off(notification, read_id)
                    ):
                        notification = {**notification, "status": "OFF"}
                    dismissed = (
                        baseline
                        and baseline.get("id") == notification.get("id")
                        and alarm_just_dismissed(
                            notification,
                            baseline.get("status"),
                            baseline.get("version"),
                        )
                    )
                    if dismissed:
                        if baseline is not previous_alarm:
                            notification = {**notification, "status": "OFF"}
                            account_dict.setdefault("dismissed_while_off", {})[key] = (
                                notification.get("id"),
                                notification.get("version"),
                            )
                        hass.bus.async_fire(
                            "alexa_media_alarm_dismissal_event",
                            event_data={
                                "device": {"id": n_dev_id},
                                "event": observed_alarm,
                            },
                        )

                    if (
                        (n_dev_id, n_id) in protected
                        and previous_alarm
                        and previous_alarm.get("id") == notification.get("id")
                    ):
                        # Keep the settled schedule, but consume the dismissal version
                        # so repeated reads cannot emit the same event twice.
                        notification = (
                            {
                                **previous_alarm,
                                "version": notification.get("version"),
                                "status": (
                                    "OFF"
                                    if previous_alarm.get("status") == "OFF"
                                    else notification.get("status")
                                ),
                            }
                            if dismissed
                            else previous_alarm
                        )
                if n_dev_id not in notifications:
                    notifications[n_dev_id] = {}
                if n_type not in notifications[n_dev_id]:
                    notifications[n_dev_id][n_type] = {}
                notifications[n_dev_id][n_type][n_id] = notification

            # Retained timer durations must keep their original time base.
            for serial, device in previous.items():
                if not isinstance(device, dict):
                    continue
                keep = invalid.get(serial, set())
                if unknown:
                    keep = keep | (device.keys() - {"Alarm", "timer_timestamp"})
                for kind in keep:
                    if kind in device:
                        notifications.setdefault(serial, {})[kind] = device[kind]
                        if kind == "Timer":
                            notifications[serial]["timer_timestamp"] = device.get(
                                "timer_timestamp", previous.get("process_timestamp")
                            )
            if partial:
                rejected.update(account_dict.get("unsettled_edits", set()) - reported)
                if periodic:
                    account_dict["last_notif_poll"] = last

        for key in account_dict.get("unsettled_edits", set()) - protected - rejected:
            serial, index = key
            settle_alarm_edit(key, safe_get(notifications, [serial, "Alarm", index]))
        held_versions = account_dict.get("dismissed_while_off", {})
        for key, held in list(held_versions.items()):
            observed = safe_get(notifications, [key[0], "Alarm", key[1]], {})
            if held != (observed.get("id"), observed.get("version")):
                held_versions.pop(key, None)
        for key, (identity, version, _, _) in list(pending_schedules.items()):
            observed = safe_get(notifications, [key[0], "Alarm", key[1]], {})
            if (
                observed.get("id") != identity
                or str(observed.get("version")) != str(version)
                or (key not in rejected and key not in protected)
            ):
                pending_schedules.pop(key, None)
        for key, (identity, _) in list(unverified_ids.items()):
            observed = safe_get(notifications, [key[0], "Alarm", key[1]], {})
            if (
                not observed
                or observed.get("id") != identity
                or (
                    identity is None
                    and key in reported
                    and key not in rejected
                    and key not in protected
                )
            ):
                unverified_ids.pop(key)
                omitted.discard(key)
        if not partial:
            for key in uncertain_reads.keys() - reported - protected:
                uncertain_reads.pop(key)
            for key in confirmations.keys() - reported - protected:
                confirmations.pop(key)
            for key in replacements.keys() - reported:
                replacements.pop(key)
        for key, (identity, version) in list(confirmed_schedules.items()):
            observed = safe_get(notifications, [key[0], "Alarm", key[1]], {})
            try:
                newer = int(observed.get("version")) > version
            except (TypeError, ValueError, OverflowError):
                newer = False
            if observed.get("id") != identity or newer:
                confirmed_schedules.pop(key)
        baselines = account_dict.get("alarm_before_disable", {})
        for key, prior in list(baselines.items()):
            serial, index = key
            observed = safe_get(notifications, [serial, "Alarm", index])
            if (
                not observed
                or observed.get("id") != prior.get("id")
                or observed.get("version") != prior.get("version")
            ):
                baselines.pop(key, None)
        account_dict["notifications"] = notifications
        # A retained row can preserve history without confirming that the
        # corresponding index is still present in the provider response.
        account_dict["reported_alarm_keys"] = reported
        account_dict["alarm_list_incomplete"] = partial
        account_dict["confirmed_partial_alarms"] = (
            (reported - rejected - protected - unverified_ids.keys())
            if partial
            else set()
        )
        if periodic and not partial:
            account_dict["notifications_pending"].clear()
            alarm_scopes.clear()
        if partial:
            for serial, index in reported:
                async_dispatcher_send(
                    hass,
                    f"{DOMAIN}_{hide_email(email)}"[:32],
                    {
                        "alarm_changed": (serial, index),
                        "unconfirmed": (serial, index) in rejected
                        or (serial, index) in protected,
                        "notification_update": {
                            "dopplerId": {"deviceSerialNumber": serial}
                        },
                    },
                )
            for serial in {
                serial
                for snapshot in (previous, notifications)
                for serial, device in snapshot.items()
                if isinstance(device, dict) and device.keys() - {"Alarm"}
            } - {serial for serial, _ in reported}:
                async_dispatcher_send(
                    hass,
                    f"{DOMAIN}_{hide_email(email)}"[:32],
                    {
                        "notification_update": {
                            "dopplerId": {"deviceSerialNumber": serial}
                        }
                    },
                )
        _LOGGER.debug(
            "%s: Updated %s notifications for %s devices at %s",
            hide_email(email),
            len(raw_notifications) if raw_notifications is not None else 0,
            len(notifications),
            dt.as_local(account_dict["notifications"]["process_timestamp"]),
        )
        # Notify sensors that the notifications snapshot has been refreshed
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(email)}"[0:32],
            (
                {"notifications_refreshed": True, "incomplete": True}
                if partial
                else {"notifications_refreshed": True}
            ),
        )
        return not partial

    # ---------------------------------------------------------------------
    # Near-real-time last_called probing (customer history), single worker
    # Initialize ONCE per account (setup_alexa), not inside http2_handler.
    # ---------------------------------------------------------------------
    def _init_last_called_probe_worker(account: dict) -> None:
        """Initialize per-account last_called probe worker trigger function."""
        account.setdefault("last_called_api_lock", asyncio.Lock())
        account.setdefault(
            "last_called_customer_history_ts", 0
        )  # ms epoch last applied
        account.setdefault("last_called_probe_backoff_s", 0.0)
        account.setdefault("last_called_probe_event", asyncio.Event())
        account.setdefault("last_called_probe_next_allowed", 0.0)  # monotonic seconds
        account.setdefault("last_called_probe_task", None)
        account.setdefault("last_called_probe_trigger_cmd", "")
        account.setdefault("last_called_probe_trigger_serial", None)
        account.setdefault("last_called_probe_trigger_ts", 0)  # newest push ts (ms)
        account.setdefault("last_called_probe_trigger", None)
        account.setdefault("last_called_activity_queue", [])
        account.setdefault("last_called_last_pushed_activity", {})
        account.setdefault("last_called_voice_emitted", set())
        account.setdefault("last_called_voice_floor_ts", 0)
        account.setdefault("last_called_voice_upper_ts", 0)
        account.setdefault("last_volumes", {})
        account.setdefault("last_equalizer", {})

        if callable(account.get("last_called_probe_trigger")):
            return

        async def _last_called_probe_worker() -> None:
            """Single worker per account: debounce bursts, then quick-retry until history >= trigger_ts."""
            skip_debounce = False
            try:
                while True:
                    account_live = _owned_account()
                    if not account_live:
                        return

                    def _debug(msg, *args):
                        if debug:
                            _LOGGER.debug("%s: " + msg, hide_email(email), *args)

                    login_live = account_live.get("login_obj")
                    if not login_live or not _network_allowed(login_live):
                        await asyncio.sleep(5)
                        continue
                    # Stop this worker if the login object has been torn down (entry
                    # reload/unload) so it cannot orphan onto a dead login and keep
                    # hammering the API across reloads.
                    if getattr(login_live, "close_requested", False) or (
                        getattr(login_live, "session", None) is not None
                        and login_live.session.closed
                    ):
                        return
                    # Skip probing while the login is unhealthy: the request would be
                    # built with a missing csrf / None header and raise a serialization
                    # TypeError, and hammering the history API while logged-out can
                    # hinder re-auth. Poll quietly until the login recovers.
                    _status = getattr(login_live, "status", None)
                    if not (_status and _status.get("login_successful")):
                        await asyncio.sleep(15)
                        continue
                    # Bounded wait so that if the login is torn down while we are
                    # idle here, the next iteration's teardown guard exits promptly
                    # instead of parking on the event forever.
                    try:
                        await asyncio.wait_for(
                            account_live["last_called_probe_event"].wait(),
                            timeout=15,
                        )
                    except asyncio.TimeoutError:
                        continue
                    account_live["last_called_probe_event"].clear()

                    if not skip_debounce:
                        await asyncio.sleep(
                            LAST_CALLED_DEBOUNCE_S
                            + random.uniform(0.0, 0.05)  # nosec B311  # noqa: S311
                        )
                        if account_live["last_called_probe_event"].is_set():
                            continue
                    skip_debounce = False

                    preempted = False
                    while True:
                        now = time.monotonic()
                        next_allowed = float(
                            account_live.get("last_called_probe_next_allowed", 0.0)
                            or 0.0
                        )
                        delay = max(0.0, next_allowed - now)
                        if delay <= 0:
                            break
                        try:
                            await asyncio.wait_for(
                                account_live["last_called_probe_event"].wait(),
                                timeout=delay,
                            )
                            account_live["last_called_probe_event"].clear()
                            preempted = True
                            break
                        except asyncio.TimeoutError:
                            break
                    if preempted:
                        continue

                    trigger_cmd = str(
                        account_live.get("last_called_probe_trigger_cmd") or "push"
                    )

                    for attempt in range(LAST_CALLED_RETRY_LIMIT + 1):
                        if account_live["last_called_probe_event"].is_set():
                            break
                        if _owned_account() is not account_live:
                            return

                        try:
                            async with _last_called_history_request(
                                account_live
                            ) as allowed:
                                if not allowed:
                                    skip_debounce = True
                                    account_live["last_called_probe_event"].set()
                                    break
                                if _owned_account() is not account_live:
                                    return
                                queue_snapshot = _snapshot_last_called_activity_queue(
                                    account_live
                                )
                                if not queue_snapshot:
                                    if trigger_cmd in (
                                        "GLOBAL_REFRESH",
                                        "SERVICE_REFRESH",
                                        "POLL_REFRESH",
                                    ):
                                        last_called = (
                                            await AlexaAPI.get_last_device_serial(
                                                login_live, items=LAST_CALLED_ITEMS
                                            )
                                        )
                                        if _owned_account() is not account_live:
                                            return
                                        if isinstance(
                                            last_called, dict
                                        ) and _valid_voice_summary(
                                            last_called.get("summary")
                                        ):
                                            await update_last_called(
                                                login_live, last_called
                                            )
                                        account_live["last_called_probe_trigger_ts"] = 0
                                    break

                                earliest_ts = min(
                                    (
                                        int(item.get("activity_ts") or 0)
                                        for item in queue_snapshot
                                        if item.get("activity_ts")
                                    ),
                                    default=0,
                                )

                                rvh_window_ms = max(
                                    LAST_CALLED_LOOKBACK_MS, 15 * 60 * 1000
                                )
                                start_time = (
                                    max(0, earliest_ts - rvh_window_ms)
                                    if earliest_ts
                                    else int((time.time() * 1000) - rvh_window_ms)
                                )
                                end_time = int(time.time() * 1000) + rvh_window_ms
                                max_record_size = max(
                                    LAST_CALLED_ITEMS, len(queue_snapshot) + 2
                                )

                                try:
                                    records = (
                                        await AlexaAPI.get_customer_history_records(
                                            login_live,
                                            start_time=start_time,
                                            end_time=end_time,
                                            max_record_size=max_record_size,
                                        )
                                    )
                                    if _owned_account() is not account_live:
                                        return
                                except TypeError as exc:
                                    # A serialization TypeError (e.g. a None header key
                                    # when the login is half-torn-down) is not transient
                                    # within a session: back off and do NOT re-arm. The
                                    # old behavior crash-looped ~every 11s, hammering the
                                    # API. Wait for the next genuine push trigger instead.
                                    backoff = max(LAST_CALLED_CONN_BACKOFF_S, 60.0)
                                    account_live["last_called_probe_next_allowed"] = (
                                        time.monotonic() + backoff
                                    )
                                    _LOGGER.warning(
                                        "%s: last_called probe API TypeError (%s): %s; "
                                        "backing off, not re-arming",
                                        hide_email(email),
                                        trigger_cmd,
                                        exc,
                                    )
                                    break

                            if records is None:
                                _LOGGER.warning(
                                    "%s: last_called probe API returned None (%s)",
                                    hide_email(email),
                                    trigger_cmd,
                                )
                                records = []

                            # 🔎 DEBUG: inspect raw history result
                            _LOGGER.debug(
                                "%s: last_called probe retrieved %s history records",
                                hide_email(email),
                                len(records or []),
                            )
                            if isinstance(records, list):
                                _debug(
                                    "last_called probe raw records (%s): %s",
                                    trigger_cmd,
                                    [
                                        {
                                            "summary": (
                                                item.get("description") or {}
                                            ).get("summary"),
                                            "response": item.get("alexaResponse"),
                                            "serial": item.get("deviceSerialNumber"),
                                            "ts": item.get("creationTimestamp"),
                                            "utteranceType": item.get("utteranceType"),
                                        }
                                        for item in records[:10]
                                        if isinstance(item, dict)
                                    ],
                                )
                            else:
                                _debug(
                                    "last_called probe returned unexpected type (%s): %r",
                                    trigger_cmd,
                                    records,
                                )

                        except asyncio.CancelledError:
                            raise
                        except AlexapyTooManyRequestsError:
                            _LOGGER.debug(
                                "%s: last_called probe rate-limited (%s); scheduling retry",
                                hide_email(email),
                                trigger_cmd,
                            )
                            skip_debounce = True
                            account_live["last_called_probe_event"].set()
                            break
                        except AlexapyLoginError:
                            account_live["last_called_probe_next_allowed"] = (
                                time.monotonic() + LAST_CALLED_LOGIN_BACKOFF_S
                            )
                            _LOGGER.debug(
                                "%s: last_called probe login error (%s); skipping",
                                hide_email(email),
                                trigger_cmd,
                            )
                            report_relogin_required(hass, login_live, email)
                            break
                        except AlexapyConnectionError as exc:
                            account_live["last_called_probe_next_allowed"] = (
                                time.monotonic() + LAST_CALLED_CONN_BACKOFF_S
                            )
                            _LOGGER.debug(
                                "%s: last_called probe connection error (%s): %s",
                                hide_email(email),
                                trigger_cmd,
                                exc,
                            )
                            break

                        existing_serials_local = set(
                            _existing_serials(hass, login_live)
                        )
                        existing_serials_local |= _entity_backed_serials(account_live)

                        payload, resolved_keys = (
                            _select_last_called_payload_from_records(
                                records,
                                queue_snapshot,
                                account_live,
                                existing_serials_local,
                            )
                        )

                        _debug(
                            "last_called queue match (%s): queued=%s matched=%s resolved=%s",
                            trigger_cmd,
                            [
                                {
                                    "serial": item.get("serial"),
                                    "customer_id": item.get("customer_id"),
                                    "activity_ts": item.get("activity_ts"),
                                    "command": item.get("command"),
                                }
                                for item in queue_snapshot
                            ],
                            (
                                {
                                    "serialNumber": payload.get("serialNumber"),
                                    "timestamp": payload.get("timestamp"),
                                    "summary": payload.get("summary"),
                                    "response": payload.get("response"),
                                }
                                if payload
                                else None
                            ),
                            sorted(resolved_keys),
                        )

                        if not payload:
                            # Drop the hints a newer voice record has overtaken;
                            # only retry for the ones still worth waiting on.
                            dropped_keys, still_pending = (
                                _drop_superseded_last_called_activity(
                                    account_live,
                                    records,
                                    queue_snapshot,
                                    existing_serials_local,
                                )
                            )
                            if dropped_keys:
                                _debug(
                                    "last_called dropped superseded queued activity (%s): %s",
                                    trigger_cmd,
                                    sorted(
                                        hide_serial(serial)
                                        for serial, _customer in dropped_keys
                                    ),
                                )
                            if still_pending and attempt < LAST_CALLED_RETRY_LIMIT:
                                await asyncio.sleep(LAST_CALLED_RETRY_DELAY_S)
                                continue

                            if trigger_cmd in (
                                "GLOBAL_REFRESH",
                                "SERVICE_REFRESH",
                                "POLL_REFRESH",
                            ):
                                _LOGGER.debug(
                                    "%s: queued activity unresolved; falling back to direct refresh",
                                    hide_email(email),
                                )

                                unresolved_keys = {
                                    (item.get("serial"), item.get("customer_id"))
                                    for item in queue_snapshot
                                    if item.get("serial")
                                }
                                _remove_last_called_activity_entries_unless_renewed(
                                    account_live, queue_snapshot, unresolved_keys
                                )

                                try:
                                    async with _last_called_history_request(
                                        account_live
                                    ) as allowed:
                                        last_called = None
                                        if allowed:
                                            if _owned_account() is not account_live:
                                                return
                                            last_called = (
                                                await AlexaAPI.get_last_device_serial(
                                                    login_live,
                                                    items=LAST_CALLED_ITEMS,
                                                )
                                            )
                                            if _owned_account() is not account_live:
                                                return
                                    if isinstance(
                                        last_called, dict
                                    ) and _valid_voice_summary(
                                        last_called.get("summary")
                                    ):
                                        await update_last_called(
                                            login_live, last_called
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except AlexapyLoginError as exc:
                                    _LOGGER.debug(
                                        "%s: fallback last_called refresh failed (%s): %s",
                                        hide_email(email),
                                        trigger_cmd,
                                        exc,
                                    )
                                    report_relogin_required(hass, login_live, email)
                                except (
                                    AlexapyTooManyRequestsError,
                                    AlexapyConnectionError,
                                ) as exc:
                                    _LOGGER.debug(
                                        "%s: fallback last_called refresh failed (%s): %s",
                                        hide_email(email),
                                        trigger_cmd,
                                        exc,
                                    )
                                account_live["last_called_probe_trigger_ts"] = 0
                                account_live["last_called_probe_event"].clear()
                                # Anything still queued arrived after the snapshot,
                                # so it has not been probed yet.
                                if account_live.get("last_called_activity_queue"):
                                    account_live["last_called_probe_event"].set()

                            break

                        account_live["last_called_probe_backoff_s"] = 0.0
                        account_live["last_called_probe_next_allowed"] = (
                            time.monotonic()
                            + LAST_CALLED_SUCCESS_PACE_S
                            + random.uniform(0.0, 0.25)  # nosec B311  # noqa: S311
                        )

                        trigger_serial = account_live.get(
                            "last_called_probe_trigger_serial"
                        )
                        _LOGGER.debug(
                            "%s: Updating last_called via %s (triggered by %s): %s",
                            hide_email(email),
                            trigger_cmd,
                            (
                                hide_serial(trigger_serial)
                                if trigger_serial
                                else "unknown"
                            ),
                            hide_serial(payload["serialNumber"]),
                        )

                        media_players = (account_live.get("entities") or {}).get(
                            "media_player"
                        ) or {}
                        for voice_record in _take_new_voice_records(
                            account_live,
                            records,
                            int(payload["timestamp"]),
                            earliest_ts,
                            existing_serials_local,
                        ):
                            player = media_players.get(voice_record["serial"])
                            hass.bus.async_fire(
                                "alexa_media_voice_command",
                                event_data={
                                    **voice_record,
                                    "entity_id": getattr(player, "entity_id", None),
                                },
                            )

                        await update_last_called(login_live, payload)
                        account_live["last_called_last_pushed_activity"][
                            payload["serialNumber"]
                        ] = payload["timestamp"]
                        _remove_last_called_activity_queue_entries(
                            account_live, resolved_keys
                        )
                        account_live["last_called_probe_trigger_ts"] = 0
                        account_live["last_called_probe_event"].clear()
                        break
            except asyncio.CancelledError:
                raise

            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception(
                    "%s: last_called probe worker crashed",
                    hide_email(email),
                )

        def _trigger_last_called_probe(
            trigger_command: str, trigger_ts_ms: int | None
        ) -> None:
            """Record newest trigger + wake worker. Does NOT cancel running worker."""
            account_live = _owned_account()
            if not account_live:
                return

            if trigger_ts_ms is not None:
                try:
                    ts = int(trigger_ts_ms)
                except (TypeError, ValueError):
                    ts = 0

                prev = int(account_live.get("last_called_probe_trigger_ts") or 0)
                if ts > prev:
                    account_live["last_called_probe_trigger_ts"] = ts
                account_live["last_called_probe_trigger_cmd"] = trigger_command
            else:
                # Manual refresh triggers clear any push watermark
                if trigger_command in (
                    "GLOBAL_REFRESH",
                    "SERVICE_REFRESH",
                    "POLL_REFRESH",
                ):
                    account_live["last_called_probe_trigger_ts"] = 0
                    account_live["last_called_probe_trigger_serial"] = None
                account_live["last_called_probe_trigger_cmd"] = trigger_command

            task = account_live.get("last_called_probe_task")
            if task is None or task.done():
                account_live["last_called_probe_task"] = (
                    hass.async_create_background_task(
                        _last_called_probe_worker(),
                        name=f"{DOMAIN}_last_called_probe_{hide_email(email)}",
                    )
                )

            account_live["last_called_probe_event"].set()

        # Store the trigger on the live account as well (so reload swaps don't strand it)
        account["last_called_probe_trigger"] = _trigger_last_called_probe

    def _is_dnd_voice_toggle(last_called: dict) -> bool:
        summary = " ".join(((last_called.get("summary") or "").strip().lower()).split())
        response = " ".join(
            ((last_called.get("response") or "").strip().lower()).split()
        )

        # Normalize apostrophes (replace smart quotes with ASCII)
        summary = summary.replace("\u2019", "'").replace("\u2018", "'")
        response = response.replace("\u2019", "'").replace("\u2018", "'")

        return (
            "do not disturb" in summary
            or "won't disturb you" in response
            or "do not disturb is now off" in response
        )

    @_catch_login_errors
    async def update_last_called(login_obj, last_called=None, force=False):
        """Update the last called device for the login_obj.

        Stores the last_called on the entry's runtime data and fires an event to
        notify listeners. Delegates storage/dispatch to the module-level
        _store_and_dispatch_last_called helper.
        """
        if not isinstance(last_called, dict) or not last_called.get("summary"):
            try:
                # Serialize calls per account to avoid parallel rate-limited requests.
                account = _owned_account()
                if account is None:
                    last_called = await AlexaAPI.get_last_device_serial(login_obj)
                else:
                    async with _last_called_history_request(account) as allowed:
                        if not allowed:
                            return
                        last_called = await AlexaAPI.get_last_device_serial(login_obj)

            except asyncio.CancelledError:
                raise

            except AlexapyTooManyRequestsError:
                _LOGGER.debug(
                    "%s: Rate limited during last_called update; skipping",
                    hide_email(email),
                )
                return

            except AlexapyLoginError:
                _LOGGER.debug(
                    "%s: Login error during last_called update",
                    hide_email(email),
                )
                report_relogin_required(hass, login_obj, email)
                return

            except AlexapyConnectionError as exc:
                _LOGGER.debug(
                    "%s: Connection error during last_called update: %s",
                    hide_email(email),
                    exc,
                )
                return

            except TypeError:
                _LOGGER.debug(
                    "%s: Error updating last_called: %s",
                    hide_email(email),
                    repr(last_called),
                )
                return

            if not isinstance(last_called, dict):
                _LOGGER.debug(
                    "%s: Error updating last_called: unexpected response %s",
                    hide_email(email),
                    repr(last_called),
                )
                return

        # Central voice-only gate
        if not _valid_voice_summary(last_called.get("summary")):
            _LOGGER.debug(
                "%s: Ignoring last_called with invalid/non-voice summary: %s",
                hide_email(email),
                repr(last_called.get("summary")),
            )
            return

        _LOGGER.debug(
            "%s: Updated last_called: %s", hide_email(email), hide_serial(last_called)
        )
        _store_and_dispatch_last_called(hass, email, last_called, force, account_data)
        await _refresh_dnd_for_last_called(login_obj, last_called)

    async def _refresh_dnd_for_last_called(login_obj, last_called: dict) -> None:
        """Refresh DND state when the last voice command toggled it."""
        if _is_dnd_voice_toggle(last_called):
            _LOGGER.debug(
                "%s: last_called indicates DND voice toggle", hide_email(email)
            )
            await update_dnd_state(login_obj)

    @_catch_login_errors
    async def update_bluetooth_state(login_obj, device_serial):
        """Update the bluetooth state on ws bluetooth event."""
        bluetooth = await AlexaAPI.get_bluetooth(login_obj)
        device = account_data["devices"]["media_player"][device_serial]

        if bluetooth is not None and "bluetoothStates" in bluetooth:
            for b_state in bluetooth["bluetoothStates"]:
                if device_serial == b_state["deviceSerialNumber"]:
                    _LOGGER.debug(
                        "%s: setting value for: %s to %s",
                        hide_email(email),
                        hide_serial(device_serial),
                        hide_serial(b_state),
                    )
                    device["bluetooth_state"] = b_state
                    return device["bluetooth_state"]
        _LOGGER.debug(
            "%s: get_bluetooth for: %s failed with %s",
            hide_email(email),
            hide_serial(device_serial),
            hide_serial(bluetooth),
        )
        return None

    async def schedule_update_dnd_state(email: str) -> None:
        """Run one deferred DND refresh after the cooldown expires."""
        await _run_deferred_dnd_update(
            hass,
            account_data,
            email,
            login_obj,
            lock=dnd_update_lock,
            pending=pending_dnd_updates,
            last_run_times=last_dnd_update_times,
            tasks=scheduled_dnd_tasks,
            refresh=update_dnd_state,
        )

    @_catch_login_errors
    async def update_dnd_state(login_obj) -> None:
        """Update the DND state on websocket DND combo event."""
        if account_data.get("dnd_updates_stopped"):
            return
        email = login_obj.email
        now = datetime.utcnow()

        async with dnd_update_lock:
            last_run = last_dnd_update_times.get(email)

            if last_run is not None and (now - last_run) < MIN_TIME_BETWEEN_SCANS:
                pending_dnd_updates[email] = True

                if (
                    email not in scheduled_dnd_tasks
                    or scheduled_dnd_tasks[email].done()
                ):
                    _LOGGER.debug(
                        "%s: Throttling active; scheduling deferred DND update.",
                        hide_email(email),
                    )
                    task = asyncio.create_task(schedule_update_dnd_state(email))
                    scheduled_dnd_tasks[email] = task
                    deferred_tasks = account_data.setdefault(
                        "deferred_dnd_tasks", set()
                    )
                    deferred_tasks.add(task)
                    task.add_done_callback(deferred_tasks.discard)
                else:
                    _LOGGER.debug(
                        "%s: Throttling active; deferred DND update already scheduled.",
                        hide_email(email),
                    )
                return

            last_dnd_update_times[email] = now

        _LOGGER.debug("%s: Updating DND state", hide_email(email))
        try:
            dnd = await AlexaAPI.get_dnd_state(login_obj)
        except asyncio.TimeoutError:
            _LOGGER.error(
                "%s: Timeout occurred while fetching DND state",
                hide_email(email),
            )
            return
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.error(
                "%s: Unexpected error while fetching DND state: %s",
                hide_email(email),
                err,
            )
            return

        if dnd is not None and "doNotDisturbDeviceStatusList" in dnd:
            async_dispatcher_send(
                hass,
                f"{DOMAIN}_{hide_email(email)}"[0:32],
                {
                    "dnd_update": dnd["doNotDisturbDeviceStatusList"],
                    # The signal name carries only the email; name the site too.
                    "url": getattr(login_obj, "url", None),
                },
            )
            return

        _LOGGER.debug("%s: get_dnd_state failed: dnd:%s", hide_email(email), dnd)

    def _schedule_notifications_refresh(
        hass,
        email: str,
        device_serial: str | None = None,
        reason: str = "",
        notification_type: str | None = None,
        alarm_index: str | None = None,
    ) -> None:
        """Mark notifications as needing refresh and ensure worker task is running.

        Refresh the full list, but only invalidate in-flight deadlines
        for notification types the push could have changed.
        """

        account = _owned_account()
        if not account:
            return

        # Only known alarm services leave timer and reminder data independent.
        # A later alarm request must not mask a push during the same read.
        alarm_only = reason in (
            "create_alarm",
            "update_alarm",
            "enable_alarm",
            "disable_alarm",
            "delete_alarm",
            "skip_next_alarm",
            "update_alarm_restore_disabled",
            "alarm_changed",
            "update_alarm_retry",
        )
        scope = device_serial or "*"
        affected = alarm_scopes.setdefault(
            scope, {scope} if scope in account["notifications_pending"] else set()
        )
        key = (
            (scope, alarm_index)
            if alarm_only and device_serial and alarm_index
            else scope
        )
        # Creation needs discovery but does not mutate any existing slot.
        if reason != "create_alarm" and notification_type not in ("Timer", "Reminder"):
            affected.add(key)
        for deadlines, alarms in notification_reads:
            if notification_type in ("Timer", "Reminder"):
                deadlines.add((scope, notification_type))
            elif reason != "create_alarm":
                alarms.add(key)
                if not alarm_only and notification_type not in ("Alarm", "MusicAlarm"):
                    deadlines.add(scope)
        account.pop("confirmed_partial_alarms", None)
        account["notifications_generation"] = (
            account.get("notifications_generation", 0) + 1
        )
        if device_serial:
            account["notifications_pending"].add(device_serial)
        else:
            # Special marker for "global" changes if you want one
            account["notifications_pending"].add("*")

        if reason:
            _LOGGER.debug(
                "%s: Scheduling notifications refresh (reason=%s, pending=%s)",
                hide_email(email),
                reason,
                account["notifications_pending"],
            )

        task = account.get("notifications_refresh_task")
        if task is not None and not task.done():
            # Already have a running worker; it'll see the new pending set
            return

        # Start new worker
        account["notifications_refresh_task"] = hass.async_create_task(
            _run_notifications_refresh(hass, email)
        )

    async def _run_notifications_refresh(hass, email: str) -> None:
        """Worker task: refresh notifications for an account if pending.

        - Uses alexapy.AlexaAPI.get_notifications(login)
        - Retries a few times if we only get None (cooldown/throttle)
        - Keep changes arriving during a fetch for the next snapshot
        """
        account = _owned_account()
        if not account:
            return
        login = account.get("login_obj")
        if not login:
            return

        handoff = False
        try:
            retries = 0
            while (
                account.get("notifications_pending", set())
                and retries <= NOTIFY_REFRESH_MAX_RETRIES
            ):
                # Detach the batch before reading so a second request survives.
                generation = account.get("notifications_generation", 0)
                replacements_at_start = account.get("alarm_replacement_generation", 0)
                snapshot = account.get("notifications")
                batch = account["notifications_pending"]
                alarm_batch = pending_alarms()
                batch_scopes = alarm_scopes.copy()
                alarm_scopes.clear()
                account["notifications_fetching"] = batch
                account["notifications_pending"] = set()
                processed = False
                try:
                    try:
                        deadlines = dict(snapshot or {})
                        read_id = next_alarm_read(account_data)
                        data, changed_devices, alarm_changes = await read_notifications(
                            login
                        )
                    except Exception as ex:
                        _LOGGER.warning(
                            "%s: get_notifications failed: %s", hide_email(email), ex
                        )
                        data = None
                    invalidated = replacements_at_start != account.get(
                        "alarm_replacement_generation", 0
                    )
                    if (
                        invalidated
                        or snapshot is not account.get("notifications")
                        or generation != account.get("notifications_generation", 0)
                    ):
                        # Do not delay a cancellation on an unaffected Echo until retry.
                        if data is not None:
                            if isinstance(data, list):
                                guard_alarm_replacements(data, snapshot, read_id)
                            publish_unaffected_notifications(
                                data, deadlines, changed_devices
                            )
                            publish_cancellations(
                                data,
                                alarm_batch | alarm_changes | changed_alarms(snapshot),
                                read_id=read_id,
                            )
                    elif data is not None:
                        processed = await process_notifications(
                            login, raw_notifications=data, read_id=read_id
                        )
                finally:
                    account["notifications_fetching"] = set()
                    if not processed:
                        # Preserve both the detached batch and any later push.
                        for serial in batch:
                            alarm_scopes.setdefault(serial, set()).update(
                                batch_scopes.get(serial, {serial})
                            )
                        account["notifications_pending"].update(batch)
                if processed:
                    retries = account["notifications_retry_count"] = 0
                    continue

                # Bound retries for both throttled and superseded reads.
                retries += 1
                account["notifications_retry_count"] = retries

                if retries > NOTIFY_REFRESH_MAX_RETRIES:
                    handoff = invalidated or generation != account.get(
                        "notifications_generation", 0
                    )
                    break
                if not account["notifications_pending"]:
                    # Nothing to do anymore, bail early
                    break

                _LOGGER.debug(
                    "%s: Notifications refresh returned None (retry %s/%s); "
                    "pending=%s; sleeping %.1fs",
                    hide_email(email),
                    retries,
                    NOTIFY_REFRESH_MAX_RETRIES,
                    account["notifications_pending"],
                    NOTIFY_REFRESH_BACKOFF,
                )
                await asyncio.sleep(NOTIFY_REFRESH_BACKOFF)

            # If we fall through, give up for now but leave pending set alone
            if account["notifications_pending"]:
                _LOGGER.debug(
                    "%s: Giving up notifications refresh after %s attempts; "
                    "still pending=%s",
                    hide_email(email),
                    retries,
                    account["notifications_pending"],
                )

        finally:
            # Always clear the task pointer so future pushes can schedule again
            account["notifications_refresh_task"] = None
            if (
                handoff
                and account["notifications_pending"]
                and _owned_account() is account
            ):
                account["notifications_refresh_task"] = hass.async_create_task(
                    _run_notifications_refresh(hass, email)
                )

    async def http2_connect() -> HTTP2EchoClient:
        """Open HTTP2 Push connection.

        This will only attempt one login before failing.
        """
        http2: Optional[HTTP2EchoClient] = None
        email = login_obj.email
        try:
            if login_obj.session.closed:
                _LOGGER.debug(
                    "%s: HTTP2 creation aborted. Session is closed.",
                    hide_email(email),
                )
                return
            http2 = HTTP2EchoClient(
                login_obj,
                msg_callback=http2_handler,
                open_callback=http2_open_handler,
                close_callback=http2_close_handler,
                error_callback=http2_error_handler,
                loop=hass.loop,
            )
            _LOGGER.debug("%s: Starting HTTP2: %s", hide_email(email), http2)
            await http2.async_run()
        except AlexapyLoginError as exception_:
            _LOGGER.debug(
                "%s: Login Error detected from http2: %s",
                hide_email(email),
                exception_,
            )
            hass.bus.async_fire(
                "alexa_media_relogin_required",
                event_data={"email": hide_email(email), "url": login_obj.url},
            )
            return
        except BaseException as exception_:  # pylint: disable=broad-except
            _LOGGER.debug(
                "%s: HTTP2 creation failed: %s", hide_email(email), exception_
            )
            return
        _LOGGER.debug("%s: HTTP2 created: %s", hide_email(email), http2)
        return http2

    @callback
    async def http2_handler(message_obj):
        # pylint: disable=too-many-branches,too-many-statements
        """Handle http2 push messages.

        This allows push notifications from Alexa to update last_called and media state.
        """

        coordinator = account_data.get("coordinator")
        account = account_data

        def _now_ms() -> int:
            return int(time.time() * 1000)

        def simulate_activity(
            device_serial: str,
            customer_id: str | None,
            trigger_command: str,
            trigger_ts_ms: int | None,
        ) -> None:
            _queue_last_called_activity(
                account,
                device_serial=device_serial,
                customer_id=customer_id,
                activity_ts=trigger_ts_ms,
                command=trigger_command,
            )
            account["last_called_probe_trigger_serial"] = device_serial
            trigger = account.get("last_called_probe_trigger")
            if callable(trigger):
                trigger(trigger_command, trigger_ts_ms)

        def _handle_volume_change_activity(
            serial: str,
            json_payload: dict,
            trigger_ts_ms: int | None,
        ) -> None:
            """Mirror alexa-remote.ts PUSH_VOLUME_CHANGE -> simulateActivity() conditions."""
            last_volumes: dict = account.setdefault("last_volumes", {})
            last_equalizer: dict = account.setdefault("last_equalizer", {})

            vol = json_payload.get("volumeSetting")
            muted = json_payload.get("isMuted")

            prev = last_volumes.get(serial)
            eq_prev = last_equalizer.get(serial)

            should_simulate = (
                eq_prev is not None
                and abs(_now_ms() - int(eq_prev.get("updated", 0)))
                < LAST_CALLED_COALESCE_WINDOW_MS
            )

            if should_simulate:
                _LOGGER.debug(
                    "[_handle_volume_change_activity] Simulating activity",
                )
                simulate_activity(
                    serial,
                    json_payload.get("destinationUserId"),
                    "PUSH_VOLUME_CHANGE",
                    trigger_ts_ms,
                )
            else:
                _LOGGER.debug(
                    "[_handle_volume_change_activity] Not simulating activity",
                )

            last_volumes[serial] = {
                "volumeSetting": vol,
                "isMuted": muted,
                "updated": _now_ms(),
            }

        def _handle_equalizer_change_activity(
            serial: str,
            json_payload: dict,
            trigger_ts_ms: int | None,
        ) -> None:
            """Mirror alexa-remote.ts PUSH_EQUALIZER_STATE_CHANGE -> simulateActivity() conditions."""
            last_volumes: dict = account.setdefault("last_volumes", {})
            last_equalizer: dict = account.setdefault("last_equalizer", {})

            bass = json_payload.get("bass")
            treble = json_payload.get("treble")
            midrange = json_payload.get("midrange")

            prev = last_equalizer.get(serial)
            vol_prev = last_volumes.get(serial)

            should_simulate = (
                prev is not None
                and prev.get("bass") == bass
                and prev.get("treble") == treble
                and prev.get("midrange") == midrange
            ) or (
                vol_prev is not None
                and abs(_now_ms() - int(vol_prev.get("updated", 0)))
                < LAST_CALLED_COALESCE_WINDOW_MS
            )

            if should_simulate:
                simulate_activity(
                    serial,
                    json_payload.get("destinationUserId"),
                    "PUSH_EQUALIZER_STATE_CHANGE",
                    trigger_ts_ms,
                )

            last_equalizer[serial] = {
                "bass": bass,
                "treble": treble,
                "midrange": midrange,
                "updated": _now_ms(),
            }

        # ---------------------------------------------------------------------
        # Main http2push parsing / dispatch
        # ---------------------------------------------------------------------
        updates = (
            message_obj.get("directive", {})
            .get("payload", {})
            .get("renderingUpdates", [])
        )
        existing_serials = set(_existing_serials(hass, login_obj))
        existing_serials |= _entity_backed_serials(account)
        for item in updates:
            try:
                resource = loads(item.get("resourceMetadata", ""))
            except JSONDecodeError:
                continue

            command = (
                resource["command"]
                if isinstance(resource, dict) and "command" in resource
                else None
            )
            try:
                json_payload = (
                    loads(resource["payload"])
                    if isinstance(resource, dict) and "payload" in resource
                    else None
                )
            except (JSONDecodeError, TypeError):
                _LOGGER.debug(
                    "%s: Skipping malformed push payload for command %s",
                    hide_email(email),
                    command,
                )
                continue
            seen_commands = account_data["http2_commands"]

            if command and json_payload:
                _LOGGER.debug(
                    "%s: Received http2push command: %s : %s",
                    hide_email(email),
                    command,
                    hide_serial(json_payload),
                )

                account["last_push_activity"] = time.time()
                serial = None
                command_time = time.time()
                if command not in seen_commands:
                    _LOGGER.debug(
                        "Adding %s to seen_commands: %s", command, seen_commands
                    )
                seen_commands[command] = command_time

                if (
                    "dopplerId" in json_payload
                    and "deviceSerialNumber" in json_payload["dopplerId"]
                ):
                    serial = json_payload["dopplerId"]["deviceSerialNumber"]
                elif (
                    "key" in json_payload
                    and "entryId" in json_payload["key"]
                    and json_payload["key"]["entryId"].find("#") != -1
                ):
                    serial = (json_payload["key"]["entryId"]).split("#")[2]
                    json_payload["key"]["serialNumber"] = serial
                else:
                    serial = None

                if command in (
                    "PUSH_AUDIO_PLAYER_STATE",
                    "PUSH_MEDIA_CHANGE",
                    "PUSH_MEDIA_PROGRESS_CHANGE",
                    "NotifyMediaSessionsUpdated",
                    "NotifyNowPlayingUpdated",
                ):
                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating media_player: %s", hide_serial(json_payload)
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"player_state": json_payload},
                        )
                    elif command == "NotifyNowPlayingUpdated":
                        _LOGGER.debug("Send NowPlaying: %s", hide_serial(json_payload))
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"now_playing": json_payload},
                        )

                elif command == "PUSH_VOLUME_CHANGE":
                    try:
                        ts = resource.get("timeStamp")
                        ts_ms = int(ts) if ts else None

                        if serial and isinstance(json_payload, dict):
                            _handle_volume_change_activity(serial, json_payload, ts_ms)

                    except Exception:
                        _LOGGER.exception(
                            "%s: http2_handler failed processing %s",
                            hide_email(email),
                            command,
                        )

                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating media_player volume: %s",
                            hide_serial(json_payload),
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"player_state": json_payload},
                        )

                elif command == "PUSH_DOPPLER_CONNECTION_CHANGE":
                    connectivity_state(account).push(serial, json_payload)
                    # Player availability update
                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating media_player availability %s",
                            hide_serial(json_payload),
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"player_state": json_payload},
                        )

                elif command == "PUSH_EQUALIZER_STATE_CHANGE":
                    # Player equalizer update
                    try:
                        ts = resource.get("timeStamp")
                        ts_ms = int(ts) if ts else None

                        if serial and isinstance(json_payload, dict):
                            _handle_equalizer_change_activity(
                                serial, json_payload, ts_ms
                            )

                    except Exception:
                        _LOGGER.exception(
                            "%s: http2_handler failed processing %s",
                            hide_email(email),
                            command,
                        )

                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating media_player equalizer state %s",
                            hide_serial(json_payload),
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"player_state": json_payload},
                        )

                elif command == "PUSH_BLUETOOTH_STATE_CHANGE":
                    # Player bluetooth update
                    bt_event = (
                        json_payload.get("bluetoothEvent")
                        if isinstance(json_payload, dict)
                        else None
                    )
                    _LOGGER.debug("bt_event: %s", bt_event)
                    bt_success = (
                        json_payload.get("bluetoothEventSuccess")
                        if isinstance(json_payload, dict)
                        else None
                    )
                    _LOGGER.debug("bt_success: %s", bt_success)
                    if (
                        serial
                        and serial in existing_serials
                        and bt_success
                        and bt_event
                        and bt_event
                        in {
                            "DEVICE_CONNECTED",
                            "DEVICE_DISCONNECTED",
                            "STREAMING_STATE_CHANGED",
                        }
                    ):
                        _LOGGER.debug(
                            "Updating media_player bluetooth %s",
                            hide_serial(json_payload),
                        )
                        bluetooth_state = await update_bluetooth_state(
                            login_obj, serial
                        )
                        _LOGGER.debug(
                            "bluetooth_state %s", hide_serial(bluetooth_state)
                        )
                        if bluetooth_state:
                            async_dispatcher_send(
                                hass,
                                f"{DOMAIN}_{hide_email(email)}"[0:32],
                                {"bluetooth_change": bluetooth_state},
                            )

                elif command == "PUSH_MEDIA_QUEUE_CHANGE":
                    # Player availability update
                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating media_player queue %s",
                            hide_serial(json_payload),
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"queue_state": json_payload},
                        )

                elif command == "PUSH_NOTIFICATION_CHANGE":
                    # Notification/alarm state changed on this device.
                    # Queue a refresh with backoff to ride out alexa-side cooldowns.
                    _schedule_notifications_refresh(
                        hass,
                        email,
                        device_serial=serial,
                        reason="PUSH_NOTIFICATION_CHANGE",
                        notification_type=(
                            json_payload.get("notificationType")
                            if isinstance(json_payload, dict)
                            else None
                        ),
                    )

                    if serial and serial in existing_serials:
                        _LOGGER.debug(
                            "Updating mediaplayer notifications: %s",
                            hide_serial(json_payload),
                        )
                        async_dispatcher_send(
                            hass,
                            f"{DOMAIN}_{hide_email(email)}"[0:32],
                            {"notification_update": json_payload},
                        )

                elif command in [
                    "PUSH_DELETE_DOPPLER_ACTIVITIES",  # Delete Alexa history,
                ]:
                    pass

                elif command in [
                    "PUSH_TODO_CHANGE",  # Update To-Do List
                    "PUSH_LIST_CHANGE",  # Clear a shopping list https://github.com/alandtse/alexa_media_player/issues/1190
                    "PUSH_LIST_ITEM_CHANGE",  # Update shopping list
                ]:
                    # The event names the list, not its contents: read it again.
                    alexa_lists = account.get("alexa_lists")
                    if alexa_lists is not None:
                        await alexa_lists.async_request_refresh()

                elif command in [
                    "PUSH_CONTENT_FOCUS_CHANGE",  # Likely prime related refocus
                    "PUSH_DEVICE_SETUP_STATE_CHANGE",  # Likely device changes mid setup
                ]:
                    _LOGGER.debug("%s currently not supported", command)
                    pass

                elif command in [
                    "PUSH_MEDIA_PREFERENCE_CHANGE",  # Disliking or liking songs, https://github.com/alandtse/alexa_media_player/issues/1599
                ]:
                    _LOGGER.debug("%s currently not supported", command)
                    pass

                elif command in [
                    "MATTER_SETUP_NOTIFICATION",  # New command observed 2026-02-20
                ]:
                    _LOGGER.debug("%s: New command; currently not supported", command)
                    pass

                else:
                    _LOGGER.debug(
                        "Unhandled command: %s with data %s. Please report at %s",
                        command,
                        hide_serial(json_payload),
                        ISSUE_URL,
                    )

                # Preserve existing http2 activity tracking + new-device discovery
                if serial in existing_serials:
                    history = account_data["http2_activity"]["serials"].get(serial)
                    if history is None or (
                        history and command_time - history[len(history) - 1][1] > 2
                    ):
                        history = [(command, command_time)]
                    else:
                        history.append([command, command_time])

                    account_data["http2_activity"]["serials"][serial] = history

                    events = []
                    for old_command, old_command_time in history:
                        if (
                            old_command
                            in {"PUSH_VOLUME_CHANGE", "PUSH_EQUALIZER_STATE_CHANGE"}
                            and command_time - old_command_time < 0.25
                        ):
                            events.append(
                                (old_command, round(command_time - old_command_time, 2))
                            )
                        elif old_command in {"PUSH_AUDIO_PLAYER_STATE"}:
                            events = []

                    if len(events) >= 4:
                        _LOGGER.debug(
                            "%s: Detected potential DND http2push change with %s events %s",
                            hide_serial(serial),
                            len(events),
                            events,
                        )
                        await update_dnd_state(login_obj)

                if (
                    serial
                    and serial not in existing_serials
                    and serial not in account_data["excluded"].keys()
                ):
                    _LOGGER.debug("Discovered new media_player %s", hide_serial(serial))
                    account_data["new_devices"] = True
                    if coordinator:
                        await coordinator.async_request_refresh()

    @callback
    async def http2_open_handler():
        """Handle http2 open."""

        email: str = login_obj.email
        _LOGGER.debug("%s: HTTP2push successfully connected", hide_email(email))
        account_data["http2error"] = 0  # set errors to 0
        account_data["http2_lastattempt"] = time.time()

    @callback
    async def http2_close_handler():
        """Handle http2 close.

        This should attempt to reconnect up to 5 times
        """
        email: str = login_obj.email
        account_data["http2"] = None
        if login_obj.close_requested:
            _LOGGER.debug(
                "%s: Close requested; will not reconnect http2", hide_email(email)
            )
            return
        if not login_obj.status.get("login_successful"):
            _LOGGER.debug(
                "%s: Login error; will not reconnect http2", hide_email(email)
            )
            return
        errors: int = account_data["http2error"]
        delay: int = 5 * 2**errors
        last_attempt = account_data["http2_lastattempt"]
        now = time.time()
        if (now - last_attempt) < delay:
            return
        http2_client = account_data["http2"]
        http2_enabled = bool(http2_client)
        while errors < 5 and not (http2_enabled):
            _LOGGER.debug(
                "%s: HTTP2 push closed; reconnect #%i in %is",
                hide_email(email),
                errors,
                delay,
            )
            account_data["http2_lastattempt"] = time.time()
            http2_client = await http2_connect()
            account_data["http2"] = http2_client
            http2_enabled = bool(http2_client)
            if http2_enabled:
                break
            errors = account_data["http2error"] = account_data["http2error"] + 1
            delay = 5 * 2**errors
            errors = account_data["http2error"]
            await asyncio.sleep(delay)
        if not http2_enabled:
            _LOGGER.debug(
                "%s: HTTP2Push connection closed; retries exceeded; polling",
                hide_email(email),
            )
        coordinator = account_data.get("coordinator")
        if coordinator:
            coordinator.update_interval = timedelta(
                seconds=scan_interval * 10 if http2_enabled else scan_interval
            )
            _LOGGER.debug(
                "HTTP2push: %s, Polling interval: %s",
                http2_enabled,
                coordinator.update_interval,
            )
            await coordinator.async_request_refresh()

    @callback
    async def http2_error_handler(message):
        """Handle http2push error.

        This currently logs the error.  In the future, this should invalidate
        the http2push and determine if a reconnect should be done.
        """
        email: str = login_obj.email
        errors = account_data["http2error"]
        _LOGGER.debug(
            "%s: Received http2push error #%i %s: type %s",
            hide_email(email),
            errors,
            message,
            type(message),
        )
        account_data["http2"] = None
        if not login_obj.close_requested and (
            login_obj.session.closed or isinstance(message, AlexapyLoginError)
        ):
            account_data["http2error"] = 5
            _LOGGER.debug("%s: Login error detected.", hide_email(email))
            hass.bus.async_fire(
                "alexa_media_relogin_required",
                event_data={"email": hide_email(email), "url": login_obj.url},
            )
            return
        account_data["http2error"] = errors + 1

    _LOGGER.debug("Setting up Alexa devices for %s", hide_email(login_obj.email))
    config = config_entry.data
    email = config.get(CONF_EMAIL)
    include_value = config_entry_option(config_entry, CONF_INCLUDE_DEVICES, "")
    include = cv.ensure_list_csv(include_value) if include_value else ""
    _LOGGER.debug("include: %s", include)
    exclude_value = config_entry_option(config_entry, CONF_EXCLUDE_DEVICES, "")
    exclude = cv.ensure_list_csv(exclude_value) if exclude_value else ""
    _LOGGER.debug("exclude: %s", exclude)
    scan_value = config_entry_option(
        config_entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
    )
    scan_interval: float = (
        scan_value.total_seconds() if isinstance(scan_value, timedelta) else scan_value
    )
    account_data["login_obj"] = login_obj
    publish_authentication(account_data)

    # Initialize the per-account probe worker exactly once here (not per push message).
    _init_last_called_probe_worker(account_data)

    _t = time.monotonic()
    http2_enabled = account_data["http2"] = await http2_connect()
    _LOGGER.debug("[BOOT] http2_connect in %.2fs", time.monotonic() - _t)
    coordinator = account_data.get("coordinator")

    # Get runtime_data for optimized coordinator
    runtime_data = (
        config_entry.runtime_data if hasattr(config_entry, "runtime_data") else None
    )

    if coordinator is None:
        _LOGGER.debug("%s: Creating optimized coordinator", hide_email(email))

        # Use optimized coordinator with debouncing
        coordinator = AlexaMediaCoordinator(
            hass=hass,
            runtime_data=runtime_data,
            update_method=async_update_data,
            scan_interval=scan_interval,
        )

        coordinator.echo_connectivity = connectivity_state(account_data)
        account_data["coordinator"] = coordinator
        # Set correct interval now that http2 status is known
        coordinator.set_http2_status(bool(http2_enabled))

        # Also store in runtime_data for type-safe access
        if runtime_data:
            runtime_data.coordinator = coordinator
    else:
        _LOGGER.debug("%s: setup_alexa: Reusing coordinator", hide_email(email))
        # Use the optimized set_http2_status method if available
        if isinstance(coordinator, AlexaMediaCoordinator):
            coordinator.set_http2_status(bool(http2_enabled))
        else:
            coordinator.update_interval = timedelta(
                seconds=scan_interval * 10 if http2_enabled else scan_interval
            )
    # Fetch initial data
    _LOGGER.debug("%s: setup_alexa: Starting coordinator refresh", hide_email(email))
    _t = time.monotonic()
    await coordinator.async_config_entry_first_refresh()
    _LOGGER.debug("[BOOT] first_refresh in %.2fs", time.monotonic() - _t)

    # Sensor forwarding is independent of the presence of Echo devices.
    if not account_data.get("account_sensor_forwarded"):
        await hass.config_entries.async_forward_entry_setups(config_entry, ["sensor"])
    # The Alexa lists belong to the account as well, not to an Echo.
    if account_data["options"].get(
        CONF_INCLUDE_ALEXA_LISTS, DEFAULT_INCLUDE_ALEXA_LISTS
    ) and not account_data.get("todo_forwarded"):
        await hass.config_entries.async_forward_entry_setups(config_entry, ["todo"])
        account_data["todo_forwarded"] = True

    # Services are registered once in async_setup; attach the setup-local callback.
    account_data["schedule_notifications_refresh"] = _schedule_notifications_refresh
    account_data["guard_alarm_replacements"] = guard_alarm_replacements
    account_data["publish_alarm_cancellations"] = publish_cancellations
    account_data["refresh_dnd_for_last_called"] = _refresh_dnd_for_last_called

    # Update last_called in background to avoid blocking
    _LOGGER.debug("%s: setup_alexa: Scheduling last_called update", hide_email(email))
    account_data["last_called_init_task"] = hass.async_create_background_task(
        _async_update_last_called_background(hass, login_obj, email),
        f"{DOMAIN}_last_called_init",
    )

    return True


async def _async_update_last_called_background(
    hass: HomeAssistant, login_obj, email: str
) -> None:
    """Update last_called in background to avoid blocking startup."""
    try:
        await _async_update_last_called_global(hass, login_obj, email)
        _LOGGER.debug("%s: Background last_called update completed", hide_email(email))

        # Record metrics
        metrics = get_metrics(hass)
        if metrics:
            metrics.record_boot_stage(f"last_called_{hide_email(email)}")
    except asyncio.CancelledError:
        # Task cancelled during unload/shutdown; propagate cancellation.
        raise
    except Exception as err:
        _LOGGER.debug(
            "%s: Background last_called update failed: %s", hide_email(email), err
        )


async def async_unload_entry(hass, entry) -> bool:
    """Unload a config entry"""
    email = entry.data["email"]
    _LOGGER.debug("Unloading entry: %s", hide_email(email))
    account = getattr(entry, "runtime_data", None)
    if account is None:
        account = get_account_or_none(hass, email, entry.data.get(CONF_URL))
    if account is None:
        # A failed setup may have left no runtime record for this entry.
        return True
    # Unload the Alexa lists first: if that fails, the account stays loaded,
    # because the list entities still use it.
    if account.get("todo_forwarded"):
        try:
            todo_unloaded = await hass.config_entries.async_forward_entry_unload(
                entry, "todo"
            )
        except Exception:
            _LOGGER.exception(
                "%s: Error unloading the Alexa lists; keeping the account loaded",
                hide_email(email),
            )
            account.pop("display_reload_scheduled", None)
            return False
        if not todo_unloaded:
            _LOGGER.error(
                "%s: Unable to unload the Alexa lists; keeping the account loaded",
                hide_email(email),
            )
            account.pop("display_reload_scheduled", None)
            return False
        account.pop("todo_forwarded", None)
    account["last_called_service_unloading"] = True
    _pop_relogin_listeners(hass, email, account)
    # Cancel the display retry before the first await so it cannot queue a
    # second reload while this unload is waiting on other tasks.
    for display_state in account.get("display_states", {}).values():
        display_state.async_stop()
    account["display_states"] = {}
    for probe in account.pop("display_probes", {}).values():
        if not probe.done():
            probe.cancel()
    for probe in account.pop("display_setup_tasks", set()):
        if not probe.done():
            probe.cancel()
    display_reload_unsub = account.pop("display_reload_unsub", None)
    if display_reload_unsub:
        display_reload_unsub()
        # The timer never dispatched. Release the budget so re-enabling the
        # entry can still make its one automatic retry.
        _DISPLAY_RELOAD_BUDGET.pop(entry.entry_id, None)
    account["dnd_updates_stopped"] = True
    deferred_dnd_tasks = list(account.get("deferred_dnd_tasks") or ())
    for task in deferred_dnd_tasks:
        if not task.done():
            task.cancel()
    for task in deferred_dnd_tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    account["deferred_dnd_tasks"] = set()
    for task_key in (
        "notifications_refresh_task",
        "notifications_init_task",
        "last_called_init_task",
        "service_update_last_called_task",
    ):
        task = account.get(task_key)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                # Expected during unload/shutdown
                pass
        account[task_key] = None
    last_called_task = account.get("last_called_probe_task")
    if last_called_task and not last_called_task.done():
        last_called_task.cancel()
        try:
            await last_called_task
        except asyncio.CancelledError:
            # Expected during unload/shutdown
            pass
        except Exception as err:  # pragma: no cover
            _LOGGER.debug(
                "%s: Exception while cancelling last_called_probe_task: %s",
                hide_email(email),
                err,
            )
    account["last_called_probe_task"] = None

    debouncer = account.get("confirm_refresh_debouncer")
    if debouncer:
        debouncer.async_cancel()
        account["confirm_refresh_debouncer"] = None

    amazon_kids = account.get("amazon_kids")
    if amazon_kids:
        amazon_kids.async_stop()
        account["amazon_kids"] = None

    account.pop("connectivity_discovery_unsub", lambda: None)()

    for component in ALEXA_COMPONENTS + DEPENDENT_ALEXA_COMPONENTS:
        try:
            if component == "notify":
                await notify_async_unload_entry(hass, entry)
            else:
                _LOGGER.debug("Forwarding unload entry to %s", component)
                await hass.config_entries.async_forward_entry_unload(entry, component)
        except Exception:
            _LOGGER.error("Error unloading: %s", component)
    await close_connections(hass, email, account)
    # Clean up config flows in progress. Another entry can share the email on a
    # different Amazon site, so match the owning entry instead of the email.
    integration_data = hass.data.get(DATA_ALEXAMEDIA, {})
    flow_key = f"{email} - {entry.data.get(CONF_URL)}"
    flows_to_remove = []
    if integration_data.get("config_flows"):
        for key, flow in integration_data["config_flows"].items():
            if not flow:
                # A completed reauth leaves a placeholder under its own key.
                if key == flow_key:
                    flows_to_remove.append(key)
                continue
            context = flow.get("context") or {}
            owner = context.get("entry_id")
            if owner is not None:
                if owner != entry.entry_id:
                    continue
            elif key != flow_key:
                continue
            _LOGGER.debug("Aborting config flow for %s: %s", hide_email(email), flow)
            flows_to_remove.append(key)
            try:
                hass.config_entries.flow.async_abort(flow.get("flow_id"))
            except UnknownFlow:
                pass
        for flow in flows_to_remove:
            integration_data["config_flows"].pop(flow)
    # The domain-level collectors belong to the last loaded account. Keep the
    # services registered for the lifetime of Home Assistant, but drop the
    # per-run metrics so a later setup starts with a clean boot record.
    other_accounts = [
        other
        for other in hass.config_entries.async_entries(DATA_ALEXAMEDIA)
        if other is not entry
        and getattr(other, "runtime_data", None) is not None
        and getattr(other, "state", ConfigEntryState.LOADED)
        in (
            ConfigEntryState.LOADED,
            ConfigEntryState.SETUP_IN_PROGRESS,
            ConfigEntryState.SETUP_RETRY,
            ConfigEntryState.SETUP_ERROR,
        )
    ]
    if not other_accounts:
        _LOGGER.debug("Removing per-run domain data")
        integration_data.pop("metrics", None)
        integration_data.pop("notify_service", None)
    if integration_data.get("config_flows") == {}:
        async_dismiss_persistent_notification(
            hass, f"alexa_media_{slugify(email)}{slugify((entry.data['url'])[7:])}"
        )
        if not other_accounts:
            _LOGGER.debug("Removing config_flows data")
            integration_data.pop("config_flows")
    elif other_accounts:
        # Another loaded entry can still start a reauth flow.
        integration_data.setdefault("config_flows", {})
    if not integration_data:
        _LOGGER.debug("Removing alexa_media data structure")
        hass.data.pop(DATA_ALEXAMEDIA, None)
    else:
        _LOGGER.debug(
            "Keeping remaining alexa_media domain records: %s",
            {key: type(value).__name__ for key, value in integration_data.items()},
        )
    _LOGGER.debug("Unloaded entry for %s", hide_email(email))
    return True


async def _retire_runtime_account(hass, email: str, entry) -> None:
    """Discard the runtime record a failed entry left behind.

    Home Assistant skips async_unload_entry when an entry in SETUP_RETRY or
    SETUP_ERROR is removed, so the runtime data (with its retained login and
    config entry) would otherwise be reused by a replacement entry for the same
    email. Only a record owned by this entry is retired.
    """
    account = getattr(entry, "runtime_data", None)
    if account is None:
        return
    if account.get("config_entry") is not entry:
        return
    # Detach the record before awaiting so nothing can re-home it mid-close.
    account["dnd_updates_stopped"] = True
    deferred_dnd_tasks = list(account.get("deferred_dnd_tasks") or ())
    for task in deferred_dnd_tasks:
        if not task.done():
            task.cancel()
    for task in deferred_dnd_tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    account["deferred_dnd_tasks"] = set()
    entry.runtime_data = None
    login_obj = account.get("login_obj")
    if login_obj is not None:
        try:
            await login_obj.close()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug(
                "%s: Unable to close login while removing entry: %s",
                hide_email(email),
                err,
            )


def _stop_display_recovery(hass, email: str, entry, *, clear_caches=False) -> None:
    """Stop display polling and pending retries owned by a removed entry.

    Home Assistant skips async_unload_entry for entries in SETUP_RETRY or
    SETUP_ERROR, so removal is the only chance to stop a display state or probe
    that an earlier partial setup created.
    """
    entry_id = getattr(entry, "entry_id", None)
    if clear_caches and entry_id:
        # A successful unload already deleted runtime_data; permanent removal
        # must still release the cross-reload display records.
        _DISPLAY_RELOAD_BUDGET.pop(entry_id, None)
        _DISPLAY_PENDING.pop(entry_id, None)
        _DISPLAY_RELOGIN_REPORTED.pop(entry_id, None)
    account = getattr(entry, "runtime_data", None)
    if account is None:
        return
    if account.get("config_entry") is not entry:
        return
    for display_state in account.get("display_states", {}).values():
        display_state.async_stop()
    account["display_states"] = {}
    for probe in account.pop("display_probes", {}).values():
        if not probe.done():
            probe.cancel()
    for probe in account.pop("display_setup_tasks", set()):
        if not probe.done():
            probe.cancel()
    unsub = account.pop("display_reload_unsub", None)
    if unsub:
        unsub()


async def async_remove_entry(hass, entry) -> bool:
    """Handle removal of an entry."""
    email = entry.data["email"]
    obfuscated_email = hide_email(email)
    account = getattr(entry, "runtime_data", None)
    if account is not None:
        _pop_relogin_listeners(hass, email, account)
    _stop_display_recovery(hass, email, entry, clear_caches=True)
    await _retire_runtime_account(hass, email, entry)
    _LOGGER.debug("Removing config entry: %s", hide_email(email))
    config_entries = getattr(hass, "config_entries", None)
    if config_entries is not None and any(
        other.entry_id != entry.entry_id and other.data.get(CONF_EMAIL) == email
        for other in config_entries.async_entries(DOMAIN)
    ):
        # AlexaPy names the cookie file by email, so the other entry uses it.
        _LOGGER.debug(
            "%s: Keeping the cookie file used by another entry", hide_email(email)
        )
        return True
    login_obj = AlexaLogin(
        url="",
        email=email,
        password="",  # nosec
        outputpath=hass.config.path,
    )
    # Delete cookiefile
    cookiefile = hass.config.path(f".storage/{DOMAIN}.{email}.cookies")
    obfuscated_cookiefile = hass.config.path(
        f".storage/{DOMAIN}.{obfuscated_email}.cookies"
    )
    if callable(getattr(AlexaLogin, "delete_cookiefile", None)):
        try:
            await login_obj.delete_cookiefile()
            if os.path.exists(cookiefile):
                _LOGGER.error(
                    "delete_cookiefile() failed;"
                    " Manually delete cookiefile before re-adding the integration: %s",
                    obfuscated_cookiefile,
                )
            else:
                _LOGGER.debug("Cookiefile %s deleted.", obfuscated_cookiefile)
        except Exception as ex:
            _LOGGER.error(
                "delete_cookiefile() exception: %s;"
                " Manually delete cookiefile before re-adding the integration: %s",
                ex,
                obfuscated_cookiefile,
            )
    else:
        if os.path.exists(cookiefile):
            try:
                await alexapy_delete_cookie(cookiefile)
                _LOGGER.debug(
                    "Successfully deleted cookiefile: %s", obfuscated_cookiefile
                )
            except (OSError, EOFError, TypeError, AttributeError) as ex:
                _LOGGER.error(
                    "alexapy_delete_cookie() exception: %s;"
                    " Manually delete cookiefile before re-adding the integration: %s",
                    ex,
                    obfuscated_cookiefile,
                )
        else:
            _LOGGER.error("Cookiefile not found: %s", obfuscated_cookiefile)
    _LOGGER.debug("Config entry %s removed.", obfuscated_email)
    return True


async def close_connections(hass, email: str, account=None) -> None:
    """Clear open aiohttp connections for email."""
    account_dict = account if account is not None else get_account_or_none(hass, email)
    if account_dict is None or account_dict.get("login_obj") is None:
        return
    login_obj = account_dict["login_obj"]
    await login_obj.save_cookiefile()
    await login_obj.close()
    _LOGGER.debug(
        "%s: Connection closed: %s", hide_email(email), login_obj.session.closed
    )


async def update_listener(hass, config_entry):
    """Update when config_entry options update."""
    runtime_data = getattr(config_entry, "runtime_data", None)
    if runtime_data is None:
        return
    reload_needed: bool = False
    for key, old_value in runtime_data["options"].items():
        new_value = config_entry_option(config_entry, key)
        if new_value is not None and new_value != old_value:
            runtime_data["options"][key] = new_value
            _LOGGER.debug(
                "Option %s changed from %s to %s",
                key,
                old_value,
                runtime_data["options"][key],
            )
            reload_needed = True
    if reload_needed:
        await hass.config_entries.async_reload(config_entry.entry_id)
        _LOGGER.debug(
            "%s options reloaded",
            runtime_data,
        )


async def test_login_status(hass, config_entry, login) -> bool:
    """Test the login status and spawn requests for info."""

    _LOGGER.debug("Testing login status: %s", login.status)
    if login.status and login.status.get("login_successful"):
        return True
    account = config_entry.data
    _LOGGER.debug("Logging in: %s %s", obfuscate(account), in_progress_instances(hass))
    _LOGGER.debug("Login stats: %s", login.stats)
    message: str = (
        f"Reauthenticate {login.email} on the [Integrations](/config/integrations) page. "
    )
    if login.stats.get("login_timestamp") != datetime(1, 1, 1):
        elaspsed_time: str = str(datetime.now() - login.stats.get("login_timestamp"))
        api_calls: int = login.stats.get("api_calls")
        message += f"Relogin required after {elaspsed_time} and {api_calls} api calls."
    host = urlparse(login.url).hostname or login.url
    async_create_persistent_notification(
        hass,
        title="Alexa Media Reauthentication Required",
        message=message,
        notification_id=f"alexa_media_{slugify(login.email)}_{slugify(host)}",
    )
    flow = hass.data[DATA_ALEXAMEDIA]["config_flows"].get(
        f"{account[CONF_EMAIL]} - {account[CONF_URL]}"
    )
    if flow:
        if flow.get("flow_id") in in_progress_instances(hass):
            _LOGGER.debug("Existing config flow detected")
            return False
        _LOGGER.debug("Stopping orphaned config flow %s", flow.get("flow_id"))
        try:
            hass.config_entries.flow.async_abort(flow.get("flow_id"))
        except UnknownFlow:
            pass
        hass.data[DATA_ALEXAMEDIA]["config_flows"][
            f"{account[CONF_EMAIL]} - {account[CONF_URL]}"
        ] = None
    _LOGGER.debug("Creating new config flow to login")
    # Reauth moves these settings from data to options, so read the effective
    # values. Indexing stale data here would raise KeyError before the flow
    # could start.
    scan_interval = config_entry_option(
        config_entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
    )
    config_entry.async_start_reauth(
        hass,
        context={"source": SOURCE_REAUTH},
        data={
            CONF_EMAIL: account[CONF_EMAIL],
            CONF_PASSWORD: account[CONF_PASSWORD],
            CONF_URL: account[CONF_URL],
            CONF_INCLUDE_ALEXA_LISTS: config_entry_option(
                config_entry, CONF_INCLUDE_ALEXA_LISTS, DEFAULT_INCLUDE_ALEXA_LISTS
            ),
            CONF_DEBUG: config_entry_option(config_entry, CONF_DEBUG, DEFAULT_DEBUG),
            CONF_INCLUDE_DEVICES: config_entry_option(
                config_entry, CONF_INCLUDE_DEVICES, ""
            ),
            CONF_EXCLUDE_DEVICES: config_entry_option(
                config_entry, CONF_EXCLUDE_DEVICES, ""
            ),
            CONF_SCAN_INTERVAL: (
                scan_interval.total_seconds()
                if isinstance(scan_interval, timedelta)
                else scan_interval
            ),
            CONF_OTPSECRET: account.get(CONF_OTPSECRET, ""),
        },
    )
    try:
        flow_obj = config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}).__next__()
        hass.data[DATA_ALEXAMEDIA]["config_flows"][
            f"{account[CONF_EMAIL]} - {account[CONF_URL]}"
        ] = flow_obj
    except StopIteration:
        _LOGGER.debug("A new config flow could not be created.")
    return False
