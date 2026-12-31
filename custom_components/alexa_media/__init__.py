"""
Support to interface with Alexa Devices.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime, timedelta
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
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.storage import Store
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
    LAST_PUSH_INACTIVITY_SECONDS,
    LOGIN_MAX_WAIT_S,
    MIN_TIME_BETWEEN_FORCED_SCANS,
    MIN_TIME_BETWEEN_SCANS,
    NOTIFICATION_COOLDOWN,
    NOTIFY_REFRESH_BACKOFF,
    NOTIFY_REFRESH_MAX_RETRIES,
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
    async_recover_login,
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
from .mobile_app import (
    MOBILE_ALARM_SOURCE,
    MOBILE_APP,
    MOBILE_TIMER_SOURCE,
    MobileTimerRun,
    expand_mobile_apps,
    merge_mobile_alarm_rows,
    merge_mobile_timer_rows,
    mobile_alarm_rows,
    mobile_notification_serial,
    mobile_timer_identity,
    mobile_timer_row,
    restore_mobile_timer_ids,
    serialize_mobile_timer_ids,
)
from .notify import async_unload_entry as notify_async_unload_entry
from .registration import async_registration_app_name
from .runtime_data import AlexaRuntimeData
from .services import AlexaMediaServices
from .todo_order import async_remove_order

_LOGGER = logging.getLogger(__name__)

PER_TASK_API_TIMEOUT = 45
ENTITY_POLL_TIMEOUT = 10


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
        "ROUTINES_3P",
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

    # AlexaPy counts keepalives as stream activity. They don't prove that
    # useful pushes are arriving, so retain the separate command check.
    now = time.time()
    last_push = account.get("last_push_activity")
    if last_push and now - float(last_push) > LAST_PUSH_INACTIVITY_SECONDS:
        return False

    last_activity = http2.last_activity
    return (
        last_activity is None
        or now - last_activity.timestamp() <= LAST_PUSH_INACTIVITY_SECONDS
    )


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
            hass, email, device_serial=None, reason="", url=None
        ):
            """Route refreshes to the requested account's setup-local worker."""
            account = get_account_or_none(hass, email, url)
            if account is None:
                return
            schedule = account.get("schedule_notifications_refresh")
            if callable(schedule):
                schedule(hass, email, device_serial=device_serial, reason=reason)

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
                        app_name=await async_registration_app_name(hass, uuid),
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
    # A previous unload may have stopped HTTP2 reconnects on runtime data that
    # survives a setup retry; this attempt owns the entry again.
    account_data.pop("http2_reconnect_stopped", None)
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
                app_name=await async_registration_app_name(hass, uuid),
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


async def _retry_sleep(delay: float) -> None:
    """Wait before an HTTP2 reconnect retry (patched by tests)."""
    await asyncio.sleep(delay)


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


def mobile_timer_store(hass, entry_id):
    """Create versioned storage scoped to this config entry."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.mobile_timers")


async def async_load_mobile_timer_ids(hass, account, entry_id):
    """Seed recovery IDs but never expose persisted state as confirmed."""
    if account.get("mobile_timer_store_loaded"):
        return
    account["mobile_timer_entry_id"] = entry_id
    store = mobile_timer_store(hass, entry_id)
    try:
        data = await store.async_load()
    except Exception as exc:
        _LOGGER.warning("Mobile timer storage load failed: %s", type(exc).__name__)
        return
    account["mobile_timer_store_loaded"] = True
    restored = restore_mobile_timer_ids(data, dt.utcnow())
    account["mobile_timer_store"] = store
    known = account.setdefault("mobile_timer_known", {})
    recovery = account.setdefault("mobile_timer_recovery", set())
    recovery.update(key for key in restored if key not in known)
    account["mobile_timer_known"] = {**restored, **known}
    # Compare against the original data so expired records are removed on refresh.
    account["mobile_timer_saved"] = data
    _LOGGER.debug("Mobile timer storage: %s IDs to revalidate", len(restored))


async def async_save_mobile_timer_ids(account):
    """Persist confirmed identities after changes; retry storage errors later."""
    store = account.get("mobile_timer_store")
    if store is None:
        return
    data = serialize_mobile_timer_ids(account.get("mobile_timer_known", {}))
    if data == account.get("mobile_timer_saved"):
        return
    try:
        await store.async_save(data)
    except Exception as exc:
        _LOGGER.warning("Mobile timer storage save failed: %s", type(exc).__name__)
        return
    account["mobile_timer_saved"] = data


def merge_cached_mobile_notifications(account, raw_notifications):
    """Project the latest confirmed mobile rows without awaiting I/O."""
    mobile_devices = {
        serial
        for serial, device in account["devices"]["media_player"].items()
        if device.get(MOBILE_APP)
    }
    if not mobile_devices:
        return raw_notifications
    alarms = [
        row.copy()
        for row in account.get("mobile_alarm_rows", [])
        if row["deviceSerialNumber"] in mobile_devices
    ]
    timers = {
        key: row
        for key, row in account.get("mobile_timer_rows", {}).items()
        if key[0] in mobile_devices
    }
    return merge_mobile_timer_rows(
        merge_mobile_alarm_rows(raw_notifications, alarms), timers, dt.utcnow()
    )


async def async_publish_notification_snapshot(
    hass,
    account,
    login,
    raw_notifications,
    owned_account,
    publish,
    *,
    read_started,
    accept_legacy=True,
    defer_mobile=False,
):
    """Publish legacy data immediately and enrich the latest snapshot separately."""
    if owned_account() is not account or account.get("last_called_service_unloading"):
        return
    if accept_legacy:
        account["legacy_notification_rows"] = raw_notifications
        account["legacy_notification_timestamp"] = dt.utcnow()
        account["legacy_notification_read_started"] = read_started
        publish(
            merge_cached_mobile_notifications(account, raw_notifications),
            account["legacy_notification_timestamp"],
            read_started=read_started,
        )
    if not any(
        device.get(MOBILE_APP) for device in account["devices"]["media_player"].values()
    ):
        return
    if defer_mobile and not accept_legacy:
        # A superseded worker read is followed by a fresh legacy read.
        # Do not republish the newer snapshot before that reread.
        return

    # Recovery callbacks must not depend on another successful legacy read.
    def schedule_mobile():
        _schedule_mobile_notification_refresh(hass, account, owned_account, publish)

    account["schedule_mobile_notification_refresh"] = schedule_mobile
    if defer_mobile:
        # The legacy refresh worker must be free to read subsequent Echo pushes
        # even while mobile I/O is suspended. Coalesce requests in one task.
        schedule_mobile()
        return
    await _async_enrich_notification_snapshot(
        hass, account, login, owned_account, publish
    )


def _schedule_mobile_notification_refresh(hass, account, owned_account, publish):
    """Coalesce mobile reads without requiring a legacy snapshot refresh."""
    if owned_account() is not account or account.get("last_called_service_unloading"):
        return
    account["mobile_notification_pending"] = True
    task = account.get("mobile_notification_task")
    if task is None or task.done():
        account["mobile_notification_task"] = hass.async_create_task(
            _run_mobile_notification_refresh(hass, account, owned_account, publish)
        )


def _schedule_mobile_inventory_recovery(account, mobile_serials):
    """Initialize alarms and revalidate saved timers after mobile discovery."""
    if mobile_serials and (
        not account.get("mobile_timer_store_loaded")
        or (
            mobile_serials.difference(account.get("mobile_alarm_observed", ()))
            and time.monotonic() >= account.get("mobile_alarm_retry_at", 0)
        )
        or any(
            serial in mobile_serials
            for serial, _ in account.get("mobile_timer_recovery", ())
        )
    ):
        account["schedule_mobile_notification_refresh"]()


async def _run_mobile_notification_refresh(hass, account, owned_account, publish):
    """Refresh mobile data independently of the legacy notification worker."""
    retried = False
    recovered = False

    def mark_recovered():
        nonlocal recovered
        recovered = True

    while (
        owned_account() is account
        and not account.get("last_called_service_unloading")
        and account.pop("mobile_notification_pending", False)
    ):
        recovered = False
        try:
            await _async_enrich_notification_snapshot(
                hass,
                account,
                account["login_obj"],
                owned_account,
                publish,
                mark_recovered,
            )
        except AlexapyLoginError:
            # Retry once after a verified recovery, including interrupted work
            # for which no subsequent push has arrived.
            if not recovered or retried:
                return
            retried = True
            account["mobile_notification_pending"] = True
        else:
            retried = False


async def _async_enrich_notification_snapshot(
    hass, account, login, owned_account, publish, on_login_recovered=None
):
    """Serialize enrichment and apply it to the latest accepted legacy snapshot."""
    async with account.setdefault("mobile_notification_lock", asyncio.Lock()):
        if owned_account() is not account or account.get(
            "last_called_service_unloading"
        ):
            return
        await async_merge_mobile_notifications(
            hass, account, login, [], owned_account, on_login_recovered
        )
        if owned_account() is not account or account.get(
            "last_called_service_unloading"
        ):
            return
        if "legacy_notification_timestamp" in account:
            publish(
                merge_cached_mobile_notifications(
                    account, account["legacy_notification_rows"]
                ),
                account["legacy_notification_timestamp"],
                read_started=account["legacy_notification_read_started"],
            )
        else:
            # A direct mobile push may precede the first legacy snapshot.
            # Retain any existing non-mobile rows, without claiming a legacy read.
            previous = account.get("notifications") or {}
            legacy = [
                row
                for serial, kinds in previous.items()
                if serial != "process_timestamp"
                for rows in kinds.values()
                for row in rows.values()
                if not (row.get(MOBILE_TIMER_SOURCE) or row.get(MOBILE_ALARM_SOURCE))
            ]
            publish(
                merge_cached_mobile_notifications(account, legacy),
                previous.get("process_timestamp"),
                read_started=account.get("notifications_read_started", 0.0),
            )


async def async_merge_mobile_notifications(
    hass,
    account_dict,
    login_obj,
    raw_notifications,
    owned_account,
    on_login_recovered=None,
):
    """Merge confirmed Android alerts into the legacy notification snapshot."""
    email = login_obj.email
    # Independent Android alarms are not included in the legacy snapshot.
    mobile_devices = {
        serial: device
        for serial, device in account_dict["devices"]["media_player"].items()
        if device.get(MOBILE_APP)
    }
    if mobile_devices:
        mobile = None
        if time.monotonic() >= account_dict.get("mobile_alarm_retry_at", 0):
            try:
                async with asyncio.timeout(10):
                    mobile = mobile_alarm_rows(
                        await AlexaAPI.get_alarms(login_obj), mobile_devices
                    )
            except AlexapyLoginError:
                if owned_account() is account_dict and not account_dict.get(
                    "last_called_service_unloading"
                ):
                    if (
                        await async_recover_login(hass, login_obj)
                        and on_login_recovered
                    ):
                        on_login_recovered()
                raise
            except Exception as exc:
                _LOGGER.debug("Mobile alarms read failed: %s", type(exc).__name__)
            if mobile is None:
                account_dict["mobile_alarm_retry_at"] = time.monotonic() + 60
            else:
                account_dict["mobile_alarm_retry_at"] = 0
                # Coverage belongs to the inventory captured before the read,
                # not endpoints discovered while the request was in flight.
                account_dict["mobile_alarm_observed"] = set(mobile_devices)
                account_dict["mobile_alarm_rows"] = mobile

        # Preserve the last complete newer snapshot on a failed/partial read.
        # Keep separate copies because the legacy sensor normalizes rows in place.
        cached_mobile = [
            row.copy()
            for row in account_dict.get("mobile_alarm_rows", [])
            if row["deviceSerialNumber"] in mobile_devices
        ]
        raw_notifications = merge_mobile_alarm_rows(raw_notifications, cached_mobile)
    # Timers are not enumerated by the legacy API. Revalidate saved
    # identities on startup and use push hints for new/changed timers.
    if mobile_devices:
        lock = account_dict.setdefault("mobile_timer_lock", asyncio.Lock())
        async with lock:
            entry_id = account_dict.get("mobile_timer_entry_id")
            if entry_id and not account_dict.get("mobile_timer_store_loaded"):
                await async_load_mobile_timer_ids(hass, account_dict, entry_id)
            hints = account_dict.setdefault("mobile_timer_hints", {})
            cached = account_dict.setdefault("mobile_timer_rows", {})
            ready = account_dict.setdefault("mobile_timer_observed", set())
            known = account_dict.setdefault("mobile_timer_known", {})
            recovery = account_dict.setdefault("mobile_timer_recovery", set())
            runs = account_dict.setdefault("mobile_timer_runs", {})
            due = account_dict.setdefault("mobile_timer_due", {})

            def timer_sensor_enabled(serial):
                sensor = (
                    account_dict.get("entities", {})
                    .get("sensor", {})
                    .get(serial, {})
                    .get("Timer")
                )
                return getattr(sensor, "enabled", True)

            def retain_due(key, run, observed_at):
                """Keep an unconsumed completion separate from active rows."""
                row = cached.get(key)
                if (
                    run.deadline <= observed_at
                    and not run.cancelled
                    and not run.fired
                    and key[0] in mobile_devices
                    and timer_sensor_enabled(key[0])
                    and row is not None
                    and dt.parse_datetime(row["triggerTime"]) == run.deadline
                ):
                    due[(*key, run.deadline)] = (row, run)

            now = dt.utcnow()
            for key, (_, run) in list(due.items()):
                if (
                    run.fired
                    or run.cancelled
                    or key[0] not in mobile_devices
                    or not timer_sensor_enabled(key[0])
                ):
                    due.pop(key)
            for key, run in list(runs.items()):
                if run.deadline <= now or key[0] not in mobile_devices:
                    retain_due(key, run, now)
                    runs.pop(key)
                    if run.deadline > now:
                        run.cancelled = True
            for key, deadline in list(known.items()):
                if dt.parse_datetime(deadline) <= now:
                    known.pop(key, None)
                    recovery.discard(key)
                    cached.pop(key, None)
            for key, row in list(cached.items()):
                if (
                    key[0] not in mobile_devices
                    or dt.parse_datetime(row["triggerTime"]) <= now
                ):
                    cached.pop(key, None)
            for key, hint in list(hints.items()):
                if time.monotonic() - hint[0] > 120:
                    hints.pop(key, None)
            pending = [
                key
                for key in dict.fromkeys([*reversed(hints), *sorted(recovery)])
                if key[0] in mobile_devices
            ]
            # Drain unattempted keys before retrying failures in attempt order.
            # A throttled lookup counts as attempted; untouched keys do not.
            attempted = account_dict.setdefault("mobile_timer_attempted", {})
            for key in list(attempted):
                if key not in pending:
                    attempted.pop(key)
            attempt_time = time.monotonic()
            if attempt_time >= account_dict.get("mobile_timer_retry_at", 0):
                batch = [key for key in pending if key not in attempted]
                if not batch:
                    batch = [
                        key for key in attempted if attempt_time - attempted[key] >= 65
                    ]
                for key in batch[:4]:
                    attempted.pop(key, None)
                    attempted[key] = time.monotonic()
                    serial, timer_id = key
                    hint = hints.get(key)
                    try:
                        async with asyncio.timeout(10):
                            status, payload = await AlexaAPI.get_timer(
                                login_obj, timer_id
                            )
                    except AlexapyLoginError:
                        if owned_account() is account_dict and not account_dict.get(
                            "last_called_service_unloading"
                        ):
                            if await async_recover_login(hass, login_obj):
                                # The worker already bounds retries after login recovery.
                                attempted.pop(key, None)
                                if on_login_recovered:
                                    on_login_recovered()
                        raise
                    except AlexapyTooManyRequestsError:
                        # Host discovery can raise instead of returning HTTP 429.
                        status, payload = 429, None
                    except Exception as exc:
                        _LOGGER.debug(
                            "Mobile timer lookup failed: %s", type(exc).__name__
                        )
                        continue
                    if status in (401, 429):
                        account_dict["mobile_timer_retry_at"] = time.monotonic() + 60
                        break
                    row = (
                        mobile_timer_row(serial, timer_id, payload)
                        if status == 200
                        else None
                    )
                    removed = status == 404 and (
                        key in known
                        or key in cached
                        or (hint and hint[1] in ("DELETE", "DELETED"))
                    )
                    current_hint = hints.get(key)
                    if current_hint != hint:
                        # Revalidate authoritative results promptly, including
                        # absence when a newer hint reports deletion.
                        if (
                            row is not None
                            or removed
                            or (
                                status == 404
                                and current_hint
                                and current_hint[1] in ("DELETE", "DELETED")
                            )
                        ):
                            attempted.pop(key, None)
                        continue
                    if row is not None:
                        ready.add(serial)
                        observed_at = dt.utcnow()
                        deadline = (
                            dt.parse_datetime(row["triggerTime"])
                            if row["status"] == "ON"
                            else None
                        )
                        run = runs.get(key)
                        if deadline is not None and deadline > observed_at:
                            if run is None or run.deadline != deadline:
                                if run is not None:
                                    retain_due(key, run, observed_at)
                                    if run.deadline > observed_at:
                                        run.cancelled = True
                                runs[key] = MobileTimerRun(deadline)
                            cached[key] = row
                            known[key] = row["triggerTime"]
                            # Schedule the verified run before any more reads or
                            # storage I/O can cross its absolute expiry.
                            if (
                                hass is not None
                                and owned_account() is account_dict
                                and not account_dict.get(
                                    "last_called_service_unloading"
                                )
                            ):
                                async_dispatcher_send(
                                    hass,
                                    f"{DOMAIN}_{hide_email(email)}"[0:32],
                                    {
                                        "mobile_timer_confirmed": (
                                            account_dict,
                                            key,
                                            merge_mobile_timer_rows(
                                                [], {key: row}, observed_at
                                            )[0],
                                            runs[key],
                                        )
                                    },
                                )
                        else:
                            if run is not None:
                                retain_due(key, run, observed_at)
                                runs.pop(key)
                                if run.deadline > observed_at and row["status"] not in (
                                    "EXPIRED",
                                    "COMPLETED",
                                ):
                                    run.cancelled = True
                            cached.pop(key, None)
                            known.pop(key, None)
                        hints.pop(key, None)
                        recovery.discard(key)
                        attempted.pop(key, None)
                    elif removed:
                        # Invalidate the exact run synchronously, before any
                        # storage/network await can cross its deadline.
                        run = runs.pop(key, None)
                        if run is not None:
                            observed_at = dt.utcnow()
                            retain_due(key, run, observed_at)
                            if run.deadline > observed_at:
                                run.cancelled = True
                        cached.pop(key, None)
                        known.pop(key, None)
                        hints.pop(key, None)
                        recovery.discard(key)
                        attempted.pop(key, None)
                        ready.add(serial)
            await async_save_mobile_timer_ids(account_dict)
            raw_notifications = merge_mobile_timer_rows(
                raw_notifications, cached, dt.utcnow()
            )
            # Retry a failed/partial recovery even if no new push arrives,
            # using the independent mobile notification refresh worker.
            storage = account_dict.get("mobile_timer_store")
            storage_pending = (
                storage is not None
                and serialize_mobile_timer_ids(known)
                != account_dict.get("mobile_timer_saved")
            ) or (entry_id and not account_dict.get("mobile_timer_store_loaded"))
            pending = {
                key for key in recovery | hints.keys() if key[0] in mobile_devices
            }
            alarm_retry_at = account_dict.get("mobile_alarm_retry_at", 0)
            now = time.monotonic()
            deadlines = []
            if storage_pending:
                storage_retry_at = account_dict.get("mobile_timer_storage_retry_at", 0)
                if storage_retry_at <= now:
                    storage_retry_at = now + 65
                    account_dict["mobile_timer_storage_retry_at"] = storage_retry_at
                deadlines.append(storage_retry_at)
            else:
                account_dict.pop("mobile_timer_storage_retry_at", None)
            if pending:
                # Untouched IDs can drain promptly; failed IDs must wait from
                # their own attempt time. Both respect the shared 429 gate.
                throttle_at = account_dict.get("mobile_timer_retry_at", 0)
                timer_retry_at = (
                    (throttle_at if throttle_at > now else now + 1)
                    if pending.difference(attempted)
                    else min(attempted[key] for key in pending) + 65
                )
                deadlines.append(max(timer_retry_at, throttle_at))
            if alarm_retry_at:
                deadlines.append(alarm_retry_at)
            if deadlines and not account_dict.get("last_called_service_unloading"):
                recovery_at = min(deadlines)
                if recovery_at <= now:
                    recovery_at = now + 1
                if account_dict.get("mobile_timer_recovery_at") != recovery_at and (
                    unsub := account_dict.pop("mobile_timer_recovery_unsub", None)
                ):
                    unsub()
                if not account_dict.get("mobile_timer_recovery_unsub"):
                    account_dict["mobile_timer_recovery_at"] = recovery_at

                    @callback
                    def retry_mobile_timer_recovery(_now):
                        account_dict.pop("mobile_timer_recovery_unsub", None)
                        account_dict.pop("mobile_timer_recovery_at", None)
                        if (
                            owned_account() is account_dict
                            and not account_dict.get("last_called_service_unloading")
                            and (
                                schedule := account_dict.get(
                                    "schedule_mobile_notification_refresh"
                                )
                            )
                        ):
                            schedule()

                    account_dict["mobile_timer_recovery_unsub"] = async_call_later(
                        hass, recovery_at - now, retry_mobile_timer_recovery
                    )
            elif unsub := account_dict.pop("mobile_timer_recovery_unsub", None):
                account_dict.pop("mobile_timer_recovery_at", None)
                unsub()
    return raw_notifications


async def setup_alexa(hass, config_entry, login_obj: AlexaLogin):
    # pylint: disable=too-many-statements,too-many-locals
    """Set up a alexa api based on host parameter."""

    debug = config_entry_option(config_entry, CONF_DEBUG, DEFAULT_DEBUG)

    # Record metrics
    metrics = get_metrics(hass)
    email = login_obj.email
    account_data = get_account_for_entry_or_email(hass, config_entry)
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

        async def _timed(coro, fallback, label):
            """Wrap a coroutine with a per-task timeout and a safe fallback.

            Allows asyncio.gather() to complete even when one slow API call
            hangs due to backoff retries.  The outer 90s backstop still guards
            the whole block.
            """
            try:
                return await asyncio.wait_for(coro, timeout=PER_TASK_API_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "%s: API call '%s' timed out after %ss; using default",
                    hide_email(email),
                    label,
                    PER_TASK_API_TIMEOUT,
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
                                    extended_entity_discovery=bool(
                                        extended_entity_discovery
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
                                        timeout=ENTITY_POLL_TIMEOUT,
                                    )
                                except asyncio.TimeoutError:
                                    _LOGGER.warning(
                                        "%s: get_entity_data timed out after %ss, "
                                        "entity states will be fetched on next cycle",
                                        hide_email(email),
                                        ENTITY_POLL_TIMEOUT,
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
        mobile_serials = set()

        # Keep cached-inventory semantics when the normalized list is new.
        _used_cached_devices = _used_cached_devices or devices is previous_api_devices
        devices = expand_mobile_apps(
            devices,
            getattr(login_obj, "uuid", None),
            notification_states,
            ascending_alarm_states,
            account_data["devices"]["media_player"],
        )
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

            if device.get(MOBILE_APP):
                account_data["excluded"].pop(serial, None)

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
            # Android configuration was already normalized using exact identity.
            if not device.get(MOBILE_APP) and ascending_alarm_states is None:
                last = account_data["devices"]["media_player"].get(serial, {})
                if "ascending_alarm" in last:
                    device["ascending_alarm"] = last["ascending_alarm"]
            elif not device.get(MOBILE_APP):
                device.pop("ascending_alarm", None)
                if "ASCENDING_ALARM_VOLUME" in device.get("capabilities", []):
                    for dev in ascending_alarm_states:
                        if (
                            dev.get("deviceSerialNumber") == serial
                            and "ascendingAlarmEnabled" in dev
                        ):
                            device["ascending_alarm"] = dev["ascendingAlarmEnabled"]
                            break

            # Keep verified mobile configuration on a failed/partial refresh.
            device.pop("notification_volume", None)
            if device.get(MOBILE_APP):
                last = account_data["devices"]["media_player"].get(serial, {})
                for key in ("notification_volume", "notification_software_version"):
                    if key in last:
                        device[key] = last[key]
            # Speaker groups report a volume too, but can't ring alarms
            if device.get(MOBILE_APP) or "TIMERS_AND_ALARMS" in device.get(
                "capabilities", []
            ):
                for dev in notification_states or []:
                    if (
                        isinstance(dev, dict)
                        and dev.get("deviceSerialNumber") == serial
                        and "volumeLevel" in dev
                        and "softwareVersion" in dev
                        and (
                            not device.get(MOBILE_APP)
                            or (
                                dev.get("deviceType") == device["deviceType"]
                                and type(dev["volumeLevel"]) is int
                                and 0 <= dev["volumeLevel"] <= 100
                                and isinstance(dev["softwareVersion"], str)
                                and dev["softwareVersion"]
                            )
                        )
                    ):
                        device["notification_volume"] = dev["volumeLevel"]
                        device["notification_software_version"] = dev["softwareVersion"]
                        account_data["devices"]["number"].setdefault(
                            serial, {"notification_volume": True}
                        )
                        break

            account_data["auth_info"] = device["auth_info"] = auth_info
            account_data["devices"]["media_player"][serial] = device
            if device.get(MOBILE_APP):
                mobile_serials.add(serial)

            if serial not in existing_serials or (
                device.get(MOBILE_APP)
                and serial not in account_data["entities"]["media_player"]
            ):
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

        _schedule_mobile_inventory_recovery(account_data, mobile_serials)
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

    def _report_dismissal(before: dict, after: dict, superseded: bool) -> None:
        """Fire the dismissal between two versions of an alarm, once."""
        if not before or not alarm_just_dismissed(
            after, before.get("status"), before.get("version")
        ):
            return
        version = int(after.get("version", "0"))
        if superseded and version < int(before["version"]):
            return
        reported_dismissals = account_data["reported_dismissals"]
        key = (after["deviceSerialNumber"], after["notificationIndex"], version)
        if key in reported_dismissals:
            return
        reported_dismissals.add(key)
        hass.bus.async_fire(
            "alexa_media_alarm_dismissal_event",
            event_data={
                "device": {"id": after["deviceSerialNumber"]},
                "event": after,
            },
        )
        if superseded:
            # The snapshot that shows this dismissal is not published.
            async_dispatcher_send(
                hass,
                f"{DOMAIN}_{hide_email(email)}"[0:32],
                {"alarm_dismissed": after},
            )

    def publish_notifications(
        raw_notifications,
        process_timestamp,
        *,
        read_started,
        stale=False,
        known=None,
    ):
        """Publish a snapshot without suspending; reconcile stale dismissals only."""
        account_dict = account_data
        current = account_dict.get("notifications", {})
        previous = (known or {}) if stale else current
        notifications = (
            {"process_timestamp": process_timestamp}
            if process_timestamp is not None
            else {}
        )

        if raw_notifications is not None:
            for notification in raw_notifications:
                n_dev_id = notification.get("deviceSerialNumber")
                if n_dev_id is None:
                    continue
                n_type = notification.get("type")
                if n_type is None:
                    continue
                if n_type == "MusicAlarm":
                    n_type = "Alarm"
                n_id = notification["notificationIndex"]
                if n_type == "Alarm" and not notification.get(MOBILE_ALARM_SOURCE):
                    restored = account_dict["alarms_restored"].get((n_dev_id, n_id), 0)
                    if read_started < restored:
                        # An edit turned this disabled alarm on for a moment.
                        notification["status"] = "OFF"
                    n_date = notification.get("originalDate")
                    n_time = notification.get("originalTime")
                    notification["date_time"] = (
                        f"{n_date} {n_time}" if n_date and n_time else None
                    )
                    previous_alarm = safe_get(previous, [n_dev_id, "Alarm", n_id], {})
                    if not previous_alarm.get(MOBILE_ALARM_SOURCE):
                        _report_dismissal(previous_alarm, notification, stale)
                    if stale:
                        # Either response can hold the step the other missed.
                        newer = safe_get(current, [n_dev_id, "Alarm", n_id], {})
                        if not newer.get(MOBILE_ALARM_SOURCE):
                            _report_dismissal(newer, notification, True)
                            _report_dismissal(notification, newer, True)

                if n_dev_id not in notifications:
                    notifications[n_dev_id] = {}
                if n_type not in notifications[n_dev_id]:
                    notifications[n_dev_id][n_type] = {}
                notifications[n_dev_id][n_type][n_id] = notification

        if stale:
            _LOGGER.debug(
                "%s: Ignoring notifications older than the current snapshot",
                hide_email(email),
            )
            async_dispatcher_send(
                hass,
                f"{DOMAIN}_{hide_email(email)}"[0:32],
                {
                    "superseded_notifications": notifications,
                    # Another config entry can listen on the same signal.
                    "config_entry_id": config_entry.entry_id,
                },
            )
            return
        account_dict["notifications"] = notifications
        _LOGGER.debug(
            "%s: Updated %s notifications for %s devices at %s",
            hide_email(email),
            len(raw_notifications) if raw_notifications is not None else 0,
            len(notifications),
            dt.as_local(process_timestamp) if process_timestamp is not None else None,
        )
        # Notify sensors that the notifications snapshot has been refreshed
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(email)}"[0:32],
            {"notifications_refreshed": True},
        )

    @_catch_login_errors
    async def process_notifications(
        login_obj,
        raw_notifications=None,
        read_started: float = 0.0,
        known: dict | None = None,
        *,
        defer_mobile: bool = False,
    ) -> bool:
        """Process raw notifications json.

        read_started is the time.monotonic() at which raw_notifications was
        requested.

        Returns True if notifications were updated, False if we skipped
        (e.g. due to cooldown, alexapy returned None or a newer read was
        already published).
        """
        email: str = login_obj.email
        account_dict = account_data

        if raw_notifications is None:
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

            account_dict["last_notif_poll"] = now

            # Small delay to let Alexa settle if we're polling explicitly
            await asyncio.sleep(4)
            read_started = time.monotonic()
            known = account_dict.get("notifications", {})
            raw_notifications = await AlexaAPI.get_notifications(login_obj)
            if raw_notifications is None:
                # Keep the last snapshot, or every alarm would look deleted.
                return False

        # Preserve upstream request ordering even though mobile enrichment
        # may complete after a subsequent legacy read.
        superseded = read_started < account_dict.get("notifications_read_started", 0.0)

        if _owned_account() is not account_dict or account_dict.get(
            "last_called_service_unloading"
        ):
            return False
        if superseded:
            publish_notifications(
                raw_notifications,
                dt.utcnow(),
                stale=True,
                known=known,
                read_started=read_started,
            )
        else:
            account_dict["notifications_read_started"] = read_started
        await async_publish_notification_snapshot(
            hass,
            account_dict,
            login_obj,
            raw_notifications,
            _owned_account,
            publish_notifications,
            read_started=read_started,
            accept_legacy=not superseded,
            defer_mobile=defer_mobile,
        )
        return not superseded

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
        if not _network_allowed(login_obj):
            return None
        try:
            bluetooth = await AlexaAPI.get_bluetooth(login_obj)
        except AlexapyLoginError:
            _LOGGER.debug(
                "%s: Login error while fetching bluetooth state", hide_email(email)
            )
            await async_recover_login(hass, login_obj)
            return None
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
        if account_data.get("dnd_updates_stopped") or not _network_allowed(login_obj):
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
        except AlexapyLoginError:
            _LOGGER.debug("%s: Login error while fetching DND state", hide_email(email))
            await async_recover_login(hass, login_obj)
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
    ) -> None:
        """Mark notifications as needing refresh and ensure worker task is running.

        device_serial is just for debug; we track a set of pending devices but
        we always refresh the full notifications payload once.
        """

        account = _owned_account()
        if not account:
            return

        # The pending set alone cannot show a second request for the same Echo.
        account["notifications_requested"].set()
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
        - Reads again if a newer read was published before this one answered
        - Clears notifications_pending when successful or when we give up
        """
        account = _owned_account()
        if not account:
            return
        if not account.get("login_obj"):
            return

        # A relogin keeps this worker but replaces the function that wakes it.
        requested = account["notifications_requested"]
        try:
            retries = 0
            reread_after = 0.0
            while (
                account.get("notifications_pending")
                or account.get("notifications_read_started", 0.0) < reread_after
            ):
                requested.clear()
                # A relogin can replace it while this worker waits.
                login = account["login_obj"]
                read_started = time.monotonic()
                known = account.get("notifications", {})
                try:
                    data = await AlexaAPI.get_notifications(login)
                except Exception as ex:
                    _LOGGER.warning(
                        "%s: get_notifications raised %s; treating as None. This may indicate an unexpected error.",
                        hide_email(email),
                        ex,
                    )
                    data = None

                published = False
                if data is not None:
                    # A later read may no longer contain this dismissal.
                    published = await process_notifications(
                        login,
                        raw_notifications=data,
                        read_started=read_started,
                        known=known,
                        defer_mobile=True,
                    )

                if requested.is_set():
                    # Publish usable data but keep the newer request pending.
                    retries = 0
                    continue
                if data is not None:
                    account["notifications_retry_count"] = 0
                    account["notifications_pending"].clear()

                    if not published:
                        # The published read started after the push, but it can
                        # still miss a change that only this response showed.
                        retries = 0
                        reread_after = time.monotonic()
                        _LOGGER.debug(
                            "%s: Notifications refresh was superseded; "
                            "reading again in at most %.1fs",
                            hide_email(email),
                            NOTIFY_REFRESH_BACKOFF,
                        )
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                requested.wait(), NOTIFY_REFRESH_BACKOFF
                            )
                        continue

                    _LOGGER.debug(
                        "%s: Refreshed notifications snapshot (pending cleared)",
                        hide_email(email),
                    )
                    return

                # If we get here, alexapy side returned None (cooldown / throttle)
                retries += 1
                account["notifications_retry_count"] = retries

                if retries > NOTIFY_REFRESH_MAX_RETRIES:
                    _LOGGER.debug(
                        "%s: Giving up notifications refresh after %s attempts",
                        hide_email(email),
                        retries,
                    )
                    account["notifications_pending"].clear()
                    return
                if not account["notifications_pending"] and not reread_after:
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

                if requested.is_set():
                    retries = 0

        finally:
            # Always clear the task pointer so future pushes can schedule again
            account["notifications_refresh_task"] = None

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

            async def _client_close_callback():
                await _schedule_http2_close_handler(http2)

            http2 = HTTP2EchoClient(
                login_obj,
                msg_callback=http2_handler,
                open_callback=http2_open_handler,
                close_callback=_client_close_callback,
                error_callback=http2_error_handler,
                loop=hass.loop,
            )
            _LOGGER.debug("%s: Starting HTTP2: %s", hide_email(email), http2)
            await http2.async_run()
        except asyncio.CancelledError as exception_:
            if http2 is not None:
                # AlexaPy's async_run() only cancels its open waiter, so its
                # stream task, ping task and independent httpx client would
                # survive the cancellation. Close the client before
                # propagating or returning; on_close() is idempotent and its
                # close callback is stopped by the unload/ownership checks.
                # Suppress cleanup errors (e.g. a closing loop) so they
                # cannot mask the cancellation or fallback path.
                with contextlib.suppress(Exception):
                    http2.on_close()
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                raise
            _LOGGER.debug(
                "%s: HTTP2 creation failed: %s", hide_email(email), exception_
            )
            return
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
                            {
                                "now_playing": json_payload,
                                "source_entry_id": config_entry.entry_id,
                            },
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
                    devices = account["devices"]["media_player"]
                    timer_key = mobile_timer_identity(json_payload, devices)
                    if timer_key:
                        hints = account.setdefault("mobile_timer_hints", {})
                        hints[timer_key] = (
                            time.monotonic(),
                            json_payload.get("eventType"),
                        )
                        while len(hints) > 32:
                            hints.pop(next(iter(hints)))
                    if mobile_notification_serial(json_payload, devices) is not None:
                        _schedule_mobile_notification_refresh(
                            hass, account, _owned_account, publish_notifications
                        )
                    # Notification/alarm state changed on this device.
                    # Queue a refresh with backoff to ride out alexa-side cooldowns.
                    _schedule_notifications_refresh(
                        hass,
                        email,
                        device_serial=serial,
                        reason="PUSH_NOTIFICATION_CHANGE",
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

        if not _reconnect_allowed():
            return
        email: str = login_obj.email
        _LOGGER.debug("%s: HTTP2push successfully connected", hide_email(email))
        account_data["http2error"] = 0  # set errors to 0
        account_data["http2_lastattempt"] = time.time()

    def _reconnect_allowed() -> bool:
        """Return whether HTTP2 reconnect retries may proceed for this entry."""
        if account_data.get("http2_reconnect_stopped"):
            return False
        if login_obj.close_requested:
            return False
        if account_data.get("login_obj") is not login_obj:
            return False
        if getattr(config_entry, "runtime_data", None) is not account_data:
            return False
        return True

    def _log_reconnect_stopped(email: str, reason: str) -> None:
        """Log why reconnect retries are stopping."""
        _LOGGER.debug("%s: Stopping http2 reconnect; %s", hide_email(email), reason)

    @callback
    async def http2_close_handler(closing_client):
        """Handle http2 close.

        This should attempt to reconnect up to 5 times
        """
        email: str = login_obj.email
        if (
            account_data.get("login_obj") is login_obj
            and account_data.get("http2") is closing_client
        ):
            # Only the owning login may clear the shared slot, and only
            # when it still holds the client that closed. After a reauth,
            # a rejected attempt from the replaced login can close while
            # the replacement client is already stored; likewise a delayed
            # callback for an earlier client must not clear a newer client
            # stored by a concurrent handler for the same login. Clearing
            # either would drop the live client's only reference.
            account_data["http2"] = None
        if login_obj.close_requested:
            _LOGGER.debug(
                "%s: Close requested; will not reconnect http2", hide_email(email)
            )
            return
        if not _reconnect_allowed():
            _log_reconnect_stopped(email, "owning login or runtime detached")
            return
        if not login_obj.status.get("login_successful"):
            _LOGGER.debug(
                "%s: Login error; will not reconnect http2", hide_email(email)
            )
            return
        alexa_lists = account_data.get("alexa_lists")
        if alexa_lists is not None:
            alexa_lists.async_push_closed()
        errors: int = account_data["http2error"]
        delay: int = 5 * 2**errors
        last_attempt = account_data["http2_lastattempt"]
        now = time.time()
        if (now - last_attempt) < delay:
            return
        http2_client = account_data["http2"]
        http2_enabled = bool(http2_client)
        while errors < 5 and not (http2_enabled):
            if not _reconnect_allowed():
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
            _LOGGER.debug(
                "%s: HTTP2 push closed; reconnect #%i in %is",
                hide_email(email),
                errors,
                delay,
            )
            account_data["http2_lastattempt"] = time.time()
            if not _reconnect_allowed():
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
            http2_client = await http2_connect()
            if not _reconnect_allowed():
                if http2_client is not None:
                    # The connect succeeded while ownership changed: close
                    # the live client instead of dropping it (its tasks and
                    # httpx client would otherwise leak). Its close callback
                    # is stopped by the ownership checks above.
                    http2_client.on_close()
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
            account_data["http2"] = http2_client
            http2_enabled = bool(http2_client)
            if http2_enabled:
                break
            errors = account_data["http2error"] = account_data["http2error"] + 1
            delay = 5 * 2**errors
            errors = account_data["http2error"]
            await _retry_sleep(delay)
            if not _reconnect_allowed():
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
        if not http2_enabled:
            _LOGGER.debug(
                "%s: HTTP2Push connection closed; retries exceeded; polling",
                hide_email(email),
            )
        coordinator = account_data.get("coordinator")
        if coordinator:
            if not _reconnect_allowed():
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
            coordinator.update_interval = timedelta(
                seconds=scan_interval * 10 if http2_enabled else scan_interval
            )
            _LOGGER.debug(
                "HTTP2push: %s, Polling interval: %s",
                http2_enabled,
                coordinator.update_interval,
            )
            if not _reconnect_allowed():
                _log_reconnect_stopped(email, "owning login or runtime detached")
                return
            await coordinator.async_request_refresh()

    def _clear_http2_reconnect_task(done_task: asyncio.Task) -> None:
        """Forget a finished HTTP2 reconnect task."""
        tasks = account_data.get("http2_reconnect_tasks")
        if isinstance(tasks, set):
            tasks.discard(done_task)

    async def _schedule_http2_close_handler(closing_client):
        """Schedule the HTTP2 close handler as a tracked task.

        AlexaPy calls ``close_callback()`` expecting a coroutine and
        schedules it itself, so this wrapper is async; it registers the
        real handler task on the runtime record so unload can cancel the
        backoff wait instead of leaving it running after unload.

        Every handler is tracked in a set, never ignored merely because
        another handler is unfinished: a failed attempt schedules a second
        close callback while the first handler is still in its retry loop,
        and a stream can drop while a successful handler still awaits the
        coordinator refresh. A single slot would lose the running task when
        the second (cooldown-guarded) task finishes and clears the slot.
        """
        if account_data.get("http2_reconnect_stopped"):
            _LOGGER.debug(
                "%s: HTTP2 reconnect stopped; ignoring close callback",
                hide_email(login_obj.email),
            )
            return
        task = hass.async_create_background_task(
            http2_close_handler(closing_client),
            f"{DOMAIN}_http2_reconnect",
        )
        account_data.setdefault("http2_reconnect_tasks", set()).add(task)
        task.add_done_callback(_clear_http2_reconnect_task)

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
        if account_data.get("login_obj") is not login_obj:
            # A replaced login's late error must not clear the replacement
            # login's client slot, corrupt its error count, or fire a
            # spurious relogin for the current entry.
            _LOGGER.debug(
                "%s: Ignoring http2push error from replaced login",
                hide_email(email),
            )
            return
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
    await async_load_mobile_timer_ids(hass, account_data, config_entry.entry_id)

    # A timer push can arrive before the first successful legacy read.
    def schedule_mobile():
        _schedule_mobile_notification_refresh(
            hass, account_data, _owned_account, publish_notifications
        )

    account_data["schedule_mobile_notification_refresh"] = schedule_mobile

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
            return False
        if not todo_unloaded:
            _LOGGER.error(
                "%s: Unable to unload the Alexa lists; keeping the account loaded",
                hide_email(email),
            )
            return False
        account.pop("todo_forwarded", None)
    # The entry is committed to unloading from here. Block new HTTP2
    # reconnect handlers before the task snapshot below so a close callback
    # racing with the platform unload cannot start a handler that outlives
    # this function. A failed list unload returned above and keeps reconnects.
    account["http2_reconnect_stopped"] = True
    account["last_called_service_unloading"] = True
    if unsub := account.pop("mobile_timer_recovery_unsub", None):
        unsub()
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
        "mobile_notification_task",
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
    # Snapshot before cancelling: done callbacks discard tasks from the set.
    http2_reconnect_tasks = list(account.get("http2_reconnect_tasks") or set())
    for task in http2_reconnect_tasks:
        if task and not task.done():
            task.cancel()
    for task in http2_reconnect_tasks:
        if task:
            try:
                await task
            except asyncio.CancelledError:
                # Expected during unload/shutdown
                pass
    account["http2_reconnect_tasks"] = set()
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
    account["last_called_service_unloading"] = True
    notification_tasks = [
        task
        for key in (
            "notifications_init_task",
            "notifications_refresh_task",
            "mobile_notification_task",
        )
        if (task := account.get(key)) is not None and not task.done()
    ]
    for task in notification_tasks:
        if not task.done():
            task.cancel()
    deferred_dnd_tasks = list(account.get("deferred_dnd_tasks") or ())
    for task in deferred_dnd_tasks:
        if not task.done():
            task.cancel()
    for task in deferred_dnd_tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    account["deferred_dnd_tasks"] = set()
    for task in notification_tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    account["notifications_init_task"] = None
    account["notifications_refresh_task"] = None
    account["mobile_notification_task"] = None
    entry.runtime_data = None
    if unsub := account.pop("mobile_timer_recovery_unsub", None):
        unsub()
    # Block new HTTP2 reconnect handlers before the snapshot below, as
    # async_unload_entry does, so a close callback racing with the awaits
    # here cannot start a handler that is absent from the snapshot.
    account["http2_reconnect_stopped"] = True
    # Home Assistant also skips unload here, so cancel every pending HTTP2
    # reconnect task instead of leaving its closure alive after removal.
    # Snapshot before cancelling: done callbacks discard tasks from the set.
    reconnect_tasks = list(account.get("http2_reconnect_tasks") or set())
    for task in reconnect_tasks:
        if task is not None and not task.done():
            task.cancel()
    for task in reconnect_tasks:
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
    account["http2_reconnect_tasks"] = set()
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
    try:
        await async_remove_order(hass, entry.entry_id)
    except OSError as err:
        _LOGGER.warning("Unable to remove the local Alexa list order: %s", err)
    email = entry.data["email"]
    obfuscated_email = hide_email(email)
    account = getattr(entry, "runtime_data", None)
    if account is not None:
        _pop_relogin_listeners(hass, email, account)
    _stop_display_recovery(hass, email, entry, clear_caches=True)
    await _retire_runtime_account(hass, email, entry)
    try:
        await mobile_timer_store(hass, entry.entry_id).async_remove()
    except OSError as err:
        _LOGGER.warning("Unable to remove mobile timer storage: %s", err)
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
