"""Acquire account activity from Alexa's recent voice history."""

import asyncio
from asyncio import timeout
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging
import random
import time

from alexapy import (
    AlexaAPI,
    AlexapyConnectionError,
    AlexapyLoginError,
    hide_email,
    hide_serial,
)
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    LAST_CALLED_429_BACKOFF_INITIAL_S,
    LAST_CALLED_429_BACKOFF_MAX_S,
    LAST_CALLED_COALESCE_WINDOW_MS,
    LAST_CALLED_CONN_BACKOFF_S,
    LAST_CALLED_ITEMS,
    LAST_CALLED_LOGIN_BACKOFF_S,
    LAST_CALLED_LOOKBACK_MS,
    LAST_CALLED_RETRY_LIMIT,
    LAST_CALLED_WAKE_ONLY_RETRY_LIMIT,
)
from .helpers import get_account_or_none, report_relogin_required

_LOGGER = logging.getLogger(__name__)
_HISTORY_REQUEST_TIMEOUT = 10.0
_HISTORY_429_INITIAL_JITTER_MAX_S = 63.0
_HISTORY_TYPE_ERROR_BACKOFF_S = 60.0
_MISSING = object()
# Timestamp bounds used by alexa-remote2 8.1.1.
_HINT_TOLERANCE_MS = 10_000
_INITIAL_WATERMARK_MS = 30_000


class _RawPushLogFilter(logging.Filter):
    """Suppress library messages containing unparsed push chunks or bodies."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Chunks can split an identifier across records. AMP logs parsed,
        # obfuscated directives separately.
        return record.msg not in ("Received raw message: %s", "HTTP2 login error: %s")


_RAW_PUSH_LOG_FILTER = _RawPushLogFilter()


def protect_push_logs() -> None:
    """Keep raw AlexaPy push payloads out of debug logs."""
    logging.getLogger("alexapy.alexahttp2").addFilter(_RAW_PUSH_LOG_FILTER)


def timestamp_ms(value):
    """Normalize Alexa timestamps for comparison and publication."""
    try:
        ts = int(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0
    return ts * 1000 if 0 < ts < 10_000_000_000 else ts


VOICE_ACTIVITY_TYPES = frozenset({"GENERAL", "CIF", "NO_TEXT_OR_AUDIO_STORED"})
MEANINGFUL_ACTIVITY_TYPES = VOICE_ACTIVITY_TYPES | {"ROUTINES_3P"}


def valid_summary(summary: object) -> bool:
    """Return true for a normalized transcript containing command text."""
    return isinstance(summary, str) and any(ch.isalnum() for ch in summary)


def activity_rejection_reason(record: object) -> str | None:
    """Explain eligibility using the same rules as activity publication."""
    if not isinstance(record, dict):
        return "malformed_record"
    serial = record.get("deviceSerialNumber")
    kind = record.get("utteranceType")
    description = record.get("description")
    summary = description.get("summary") if isinstance(description, dict) else None
    if not isinstance(serial, str) or not serial.strip():
        return "missing_serial"
    if not isinstance(kind, str) or kind not in MEANINGFUL_ACTIVITY_TYPES:
        return "unsupported_utterance_type"
    if kind in VOICE_ACTIVITY_TYPES and not valid_summary(summary):
        return "invalid_summary"
    if timestamp_ms(record.get("creationTimestamp")) <= 0:
        return "invalid_timestamp"
    return None


def activity_log_fields(record: object) -> tuple:
    """Return only bounded, redacted metadata; never log raw RVH fields."""
    if not isinstance(record, dict):
        return ("", 0, "UNKNOWN")
    serial = record.get("deviceSerialNumber")
    kind = record.get("utteranceType")
    known_types = MEANINGFUL_ACTIVITY_TYPES | {
        "DEVICE_ARBITRATION",
        "ASR_TIMEOUT",
        "WAKE_WORD_ONLY",
    }
    return (
        hide_serial(serial) if isinstance(serial, str) else "",
        timestamp_ms(record.get("creationTimestamp")),
        kind if isinstance(kind, str) and kind in known_types else "UNKNOWN",
    )


def eligible_activity(record):
    """Normalize meaningful parent activity without inventing a transcript."""
    if activity_rejection_reason(record) is not None:
        return None
    serial = record.get("deviceSerialNumber")
    kind = record.get("utteranceType")
    description = record.get("description")
    summary = description.get("summary") if isinstance(description, dict) else None
    timestamp = timestamp_ms(record.get("creationTimestamp"))
    return {
        "serialNumber": serial,
        "timestamp": timestamp,
        "summary": summary.strip() if valid_summary(summary) else None,
        "response": str(record.get("alexaResponse") or "").strip() or None,
        "utterance_type": kind,
    }


def activity_key(record: dict, payload: dict) -> tuple[str, int, str | None]:
    """Identify a parent interaction even if Alexa later revises its response."""
    key = record.get("recordKey")
    return (
        payload["serialNumber"],
        payload["timestamp"],
        key if isinstance(key, str) and key else None,
    )


def _same_push_settings(previous: tuple, current: tuple) -> bool:
    """Compare JSON settings with JavaScript strict equality."""
    for before, after in zip(previous, current, strict=True):
        if type(before) in (int, float) and type(after) in (int, float):
            if before != after:
                return False
        elif isinstance(before, (bool, str)) and type(before) is type(after):
            if before != after:
                return False
        elif before is not after:
            return False
    return True


def network_allowed(login) -> bool:
    """Check that the Alexa session can still make requests."""
    return (
        not login.close_requested
        and not login.session.closed
        and login.status.get("login_successful", False)
    )


@asynccontextmanager
async def history_request(hass, account, login) -> AsyncIterator[bool]:
    """Serialize history reads and set the cooldown before releasing the lock."""
    lock = account.setdefault("last_called_api_lock", asyncio.Lock())
    if lock.locked():
        _LOGGER.debug(
            "%s: Waiting for Alexa history request lock", hide_email(login.email)
        )
    async with lock:
        allowed = (
            not account.get("last_called_unloading")
            and account.get("login_obj", login) is login
            and get_account_or_none(hass, login.email, getattr(login, "url", None))
            is account
            and network_allowed(login)
            and time.monotonic() >= account.get("activity_backoff_until", 0)
        )
        try:
            if allowed:
                async with timeout(_HISTORY_REQUEST_TIMEOUT):
                    yield True
            else:
                yield False
        except AlexapyTooManyRequestsError:
            previous = account.get("activity_429_backoff", 0)
            backoff = min(
                max(
                    previous * 2,
                    LAST_CALLED_429_BACKOFF_INITIAL_S,
                    random.uniform(  # nosec B311
                        LAST_CALLED_429_BACKOFF_INITIAL_S,
                        _HISTORY_429_INITIAL_JITTER_MAX_S,
                    ),
                ),
                LAST_CALLED_429_BACKOFF_MAX_S,
            )
            account["activity_429_backoff"] = backoff
            account["activity_backoff_reason"] = "throttled"
            account["activity_backoff_until"] = (
                time.monotonic()
                + backoff
                + random.uniform(0, min(5, backoff * 0.1))  # nosec B311
            )
            raise
        except AlexapyLoginError:
            account["activity_backoff_reason"] = "login"
            account["activity_backoff_until"] = (
                time.monotonic() + LAST_CALLED_LOGIN_BACKOFF_S
            )
            report_relogin_required(hass, login, login.email)
            raise
        except TypeError:
            account["activity_backoff_reason"] = "serialization"
            account["activity_backoff_until"] = (
                time.monotonic() + _HISTORY_TYPE_ERROR_BACKOFF_S
            )
            raise
        except (AlexapyConnectionError, TimeoutError) as error:
            account["activity_backoff_reason"] = "connection"
            account["activity_backoff_until"] = (
                time.monotonic() + LAST_CALLED_CONN_BACKOFF_S
            )
            if isinstance(error, TimeoutError):
                _LOGGER.debug(
                    "%s: Alexa history request timed out", hide_email(login.email)
                )
                raise AlexapyConnectionError(
                    "Alexa history request timed out"
                ) from error
            raise


ACTIVITY_INITIAL_INTERVAL = 3.0
_ACTIVITY_MIN_INTERVAL = 1.0
_ACTIVITY_MAX_INTERVAL = 5.0
_ACTIVITY_STEP = 0.25


@dataclass
class ActivityTiming:
    """Timing learned from unambiguous successful SA cycles."""

    interval: float
    first_probe_successes: int = 0
    previous_interval: float | None = None
    last_adjustment_reason: str | None = None

    @classmethod
    def from_storage(cls, data: object) -> "ActivityTiming":
        """Restore validated timing, never an in-progress success streak."""

        def valid_interval(value):
            return (
                type(value) in (int, float)
                and _ACTIVITY_MIN_INTERVAL <= value <= _ACTIVITY_MAX_INTERVAL
            )

        if not isinstance(data, dict) or not valid_interval(data.get("interval")):
            return cls(ACTIVITY_INITIAL_INTERVAL)
        previous = data.get("previous_interval")
        reason = data.get("last_adjustment_reason")
        return cls(
            float(data["interval"]),
            previous_interval=float(previous) if valid_interval(previous) else None,
            last_adjustment_reason=(
                reason if isinstance(reason, str) and reason.strip() else None
            ),
        )

    def storage_data(self) -> dict:
        """Serialize learned values only."""
        return {
            "interval": self.interval,
            "previous_interval": self.previous_interval,
            "last_adjustment_reason": self.last_adjustment_reason,
        }

    def record_success(self, attempt: int) -> bool:
        """Record a confirmed success, returning whether the interval changed."""
        if attempt == 1:
            self.first_probe_successes += 1
            if self.first_probe_successes < 5:
                return False
            interval = max(_ACTIVITY_MIN_INTERVAL, self.interval - _ACTIVITY_STEP)
            reason = "five consecutive first-probe successes"
        elif attempt in (2, 3):
            self.first_probe_successes = 0
            interval = min(
                _ACTIVITY_MAX_INTERVAL, self.interval + (attempt - 1) * _ACTIVITY_STEP
            )
            reason = "second-probe success" if attempt == 2 else "third-probe success"
        else:
            return False
        if interval == self.interval:
            return False
        self.first_probe_successes = 0
        self.previous_interval = self.interval
        self.interval = interval
        self.last_adjustment_reason = reason
        return True


def activity_timing_store(hass, entry_id: str) -> Store:
    """Isolate learned timing by config entry, without storing credentials."""
    return Store(hass, 1, f"{DOMAIN}.activity_timing.{entry_id}", atomic_writes=True)


async def async_load_activity_timing(hass, account, entry_id: str) -> None:
    """Load before creating the worker or connecting push."""
    if "activity_timing" in account:
        return
    store = activity_timing_store(hass, entry_id)
    try:
        data = await store.async_load()
    except (HomeAssistantError, OSError, ValueError):
        _LOGGER.warning("Unable to load Alexa activity timing; using default")
        data = None
    account["activity_timing"] = ActivityTiming.from_storage(data)
    account["activity_timing_store"] = store


@dataclass(frozen=True)
class ActivityHint:
    """A simulated activity for the device and profile that sent the push."""

    serial: str
    customer: str
    timestamp: int


class ActivityWorker:
    """Match live account push hints against one RVH page at a time."""

    def __init__(self, hass, account, login, publish):
        self.hass = hass
        self.account = account
        self.login = login
        self.publish = publish
        self.pending: list[ActivityHint] = []
        self.watermarks: dict[str, int] = account.setdefault("activity_watermarks", {})
        self.email = hide_email(login.email)
        self.stopped = False
        self.task: asyncio.Task | None = None
        self.deadline: float | None = None
        self.misses = 0
        self.timing = account.setdefault(
            "activity_timing", ActivityTiming(ACTIVITY_INITIAL_INTERVAL)
        )
        self.cycle_interval = self.timing.interval
        self.cycle_key: tuple[str, str] | None = None
        self.cycle_clean = False
        self.volumes: dict[str, tuple[tuple, int]] = {}
        self.equalizers: dict[str, tuple[tuple, int]] = {}
        _LOGGER.debug("%s: Created account activity worker", self.email)

    @classmethod
    def for_account(cls, hass, account, login, publish):
        """Reuse the live worker while setup keeps the same login."""
        worker = account.get("activity_worker")
        if worker is not None:
            if worker.login is login and not worker.stopped:
                worker.publish = publish
                return worker
            worker.stop()
        worker = account["activity_worker"] = cls(hass, account, login, publish)
        return worker

    def stop(self) -> None:
        """Retire a replaced worker and cancel its outstanding request."""
        self.stopped = True
        self.pending.clear()
        self.deadline = None
        if self.task is not None:
            self.task.cancel()

    def observe_volume(self, serial: str, payload: dict) -> None:
        """Recognize first or unchanged volume state, or a nearby equalizer push."""
        settings = (
            payload.get("volumeSetting", _MISSING),
            payload.get("isMuted", _MISSING),
        )
        self._observe(
            "volume", serial, payload, settings, self.volumes, self.equalizers
        )

    def observe_equalizer(self, serial: str, payload: dict) -> None:
        """Recognize first or unchanged equalizer state, or a nearby volume push."""
        settings = tuple(
            payload.get(key, _MISSING) for key in ("bass", "treble", "midrange")
        )
        self._observe(
            "equalizer", serial, payload, settings, self.equalizers, self.volumes
        )

    def _observe(self, kind, serial, payload, settings, cache, other_cache):
        now = int(time.monotonic() * 1000)
        previous = cache.get(serial)
        other = other_cache.get(serial)
        if previous is None:
            reason = f"first {kind}"
        elif _same_push_settings(previous[0], settings):
            reason = f"repeated {kind}"
        elif other and now - other[1] < LAST_CALLED_COALESCE_WINDOW_MS:
            reason = f"paired {kind}"
        else:
            reason = None
        if reason:
            self.hint(serial, payload.get("destinationUserId"), reason)
        else:
            _LOGGER.debug("%s: Activity hint rejected: isolated %s", self.email, kind)
        cache[serial] = (settings, now)

    def hint(self, serial: str, customer: str | None, reason: str) -> None:
        """Queue a device/profile entry using local push receipt time."""
        if self.stopped or self.account.get("last_called_unloading"):
            _LOGGER.debug("%s: Activity hint rejected: worker stopping", self.email)
            return
        if not isinstance(serial, str) or not serial.strip():
            return
        if not isinstance(customer, str) or not customer:
            _LOGGER.debug("%s: Activity hint rejected: missing profile", self.email)
            return
        if (
            self.task is not None
            and not self.task.done()
            and self.deadline is not None
            and any(
                hint.serial == serial and hint.customer == customer
                for hint in self.pending
            )
        ):
            _LOGGER.debug(
                "%s: Activity hint coalesced: device=%s pending=%d",
                self.email,
                hide_serial(serial),
                len(self.pending),
            )
            return

        start_worker = self.task is None or self.task.done()
        if start_worker:
            self.pending.clear()
            self.misses = 0
            self.cycle_interval = self.timing.interval
            self.cycle_key = (serial, customer)
            self.cycle_clean = True
        elif (serial, customer) != self.cycle_key:
            self.cycle_clean = False
        receipt_ms = int(time.time() * 1000)
        self.pending.append(ActivityHint(serial, customer, receipt_ms))
        self.deadline = time.monotonic() + self.cycle_interval
        if start_worker:
            self.task = self.hass.async_create_background_task(
                self.run(), f"alexa_media.activity.{self.email}"
            )
        _LOGGER.debug(
            "%s: Activity hint accepted (%s): device=%s receipt_ms=%d pending=%d",
            self.email,
            reason,
            hide_serial(serial),
            receipt_ms,
            len(self.pending),
        )

    def match(self, records: list, covered: tuple[ActivityHint, ...]) -> list[dict]:
        """Match the live queue; retire non-wake matches after traversal."""
        oldest_first = sorted(
            (
                (record, timestamp_ms(record.get("creationTimestamp")))
                for record in records
                if isinstance(record, dict)
            ),
            key=lambda pair: pair[1],
        )
        matched = []
        unresolved = []
        outcome = "miss"
        cold_floor = int(time.time() * 1000) - _INITIAL_WATERMARK_MS
        for hint in self.pending:
            floor = self.watermarks.get(hint.serial, cold_floor)
            found = [
                (record, timestamp)
                for record, timestamp in oldest_first
                if record.get("deviceSerialNumber") == hint.serial
                and record.get("customerId") == hint.customer
                and timestamp >= hint.timestamp - _HINT_TOLERANCE_MS
                and (
                    timestamp > floor
                    or (
                        timestamp > cold_floor
                        and (payload := eligible_activity(record)) is not None
                        and activity_key(record, payload)
                        not in self.account.get("published_activity", set())
                    )
                )
            ]
            resolved = False
            for index, (record, timestamp) in enumerate(found):
                if timestamp <= floor:
                    # An out-of-order record may publish an individual event,
                    # but cannot retire a new hint or roll back its watermark.
                    self.cycle_clean = False
                    matched.append(record)
                    continue
                if record.get("utteranceType") == "WAKE_WORD_ONLY":
                    if index == 0 and self.misses and len(found) > 1:
                        continue
                    if not resolved and outcome != "matched":
                        outcome = "wake only"
                else:
                    self.watermarks[hint.serial] = timestamp
                    resolved = True
                matched.append(record)
            if resolved:
                outcome = "matched"
            else:
                unresolved.append(hint)

        self.pending[:] = unresolved
        if outcome == "matched":
            self.misses = 0
        elif any(hint in covered for hint in self.pending):
            self.misses += 1
            limit = (
                LAST_CALLED_WAKE_ONLY_RETRY_LIMIT
                if outcome == "wake only"
                else LAST_CALLED_RETRY_LIMIT
            )
            if self.misses > limit:
                _LOGGER.debug(
                    "%s: Activity retry exhausted: outcome=%s misses=%d retiring=%d",
                    self.email,
                    outcome,
                    self.misses,
                    sum(hint in covered for hint in self.pending),
                )
                self.cycle_clean = False
                self.pending[:] = [hint for hint in self.pending if hint not in covered]
                self.misses = 0
        _LOGGER.debug(
            "%s: Activity match: records=%d matched=%d unresolved=%d (%s)",
            self.email,
            len(records),
            len(matched),
            len(self.pending),
            outcome,
        )
        if _LOGGER.isEnabledFor(logging.DEBUG):
            match_counts = Counter(map(id, matched))
            for record in records:
                serial, timestamp, kind = activity_log_fields(record)
                _LOGGER.debug(
                    "%s: RVH record: device=%s timestamp_ms=%d type=%s "
                    "eligibility=%s hint_matches=%d",
                    self.email,
                    serial,
                    timestamp,
                    kind,
                    activity_rejection_reason(record) or "eligible",
                    match_counts[id(record)],
                )
        return matched

    async def run(self) -> None:
        """Own the debounce and retries in one cancellable account task."""
        attempts = 0
        first_success = None
        learned = False
        finished = False
        _LOGGER.debug(
            "%s: Activity cycle started: interval=%.2f s pending=%d",
            self.email,
            self.cycle_interval,
            len(self.pending),
        )
        try:
            while True:
                while self.pending:
                    deadline = self.deadline
                    if deadline is not None:
                        await asyncio.sleep(max(0, deadline - time.monotonic()))
                        if self.deadline != deadline:
                            # A distinct hint postponed the read while we slept.
                            continue
                    self.deadline = None
                    covered = tuple(self.pending)
                    records = await self.read_page()
                    attempts += 1
                    if (
                        records is None
                        or self.stopped
                        or self.account.get("last_called_unloading")
                        or self.account.get("login_obj") is not self.login
                        or get_account_or_none(
                            self.hass,
                            self.login.email,
                            getattr(self.login, "url", None),
                        )
                        is not self.account
                    ):
                        return
                    matched = self.match(records, covered)
                    # A completed read owns the next retry, including when a push
                    # proposed a deadline while the request was in flight.
                    self.deadline = (
                        time.monotonic() + self.cycle_interval if self.pending else None
                    )
                    if (
                        matched
                        and await self.publish(matched)
                        and first_success is None
                    ):
                        first_success = attempts
                if self.cycle_clean and first_success in (1, 2, 3):
                    learned = True
                    if self.timing.record_success(first_success):
                        _LOGGER.info(
                            "%s: Activity acquisition interval %.2f -> %.2f s (%s)",
                            self.email,
                            self.timing.previous_interval,
                            self.timing.interval,
                            self.timing.last_adjustment_reason,
                        )
                        if store := self.account.get("activity_timing_store"):
                            try:
                                await store.async_save(self.timing.storage_data())
                            except (HomeAssistantError, OSError):
                                _LOGGER.warning("Unable to save Alexa activity timing")
                    for listener in tuple(
                        self.account.get("activity_timing_listeners", ())
                    ):
                        listener()
                if not self.pending:
                    break
                # A push accepted during timing persistence belongs to a new cycle.
                attempts = 0
                first_success = None
                learned = False
                self.misses = 0
                self.cycle_interval = self.timing.interval
                self.cycle_key = (self.pending[0].serial, self.pending[0].customer)
                self.cycle_clean = all(
                    (hint.serial, hint.customer) == self.cycle_key
                    for hint in self.pending
                )
                self.deadline = time.monotonic() + self.cycle_interval
            finished = True
        except Exception as error:
            _LOGGER.debug(
                "%s: Activity worker stopped (%s)", self.email, type(error).__name__
            )
        finally:
            _LOGGER.debug(
                "%s: Activity cycle ended: completed=%s attempts=%d "
                "first_publication_attempt=%s clean=%s timing_sample=%s "
                "interval=%.2f s first_probe_successes=%d pending=%d",
                self.email,
                finished,
                attempts,
                first_success,
                self.cycle_clean,
                learned,
                self.timing.interval,
                self.timing.first_probe_successes,
                len(self.pending),
            )
            self.pending.clear()
            self.deadline = None
            self.misses = 0

    async def read_page(self) -> list | None:
        """Read one page under the account's shared timeout and cooldown."""
        while True:
            delay = self.account.get("activity_backoff_until", 0) - time.monotonic()
            if delay > 0:
                self.cycle_clean = False
                await asyncio.sleep(delay)
            lock = self.account.get("last_called_api_lock")
            if lock is not None and lock.locked():
                self.cycle_clean = False
            try:
                async with history_request(
                    self.hass, self.account, self.login
                ) as allowed:
                    if allowed:
                        oldest = min(hint.timestamp for hint in self.pending)
                        now = int(time.time() * 1000)
                        start = max(0, min(now, oldest) - LAST_CALLED_LOOKBACK_MS)
                        records = await AlexaAPI.get_customer_history_records(
                            self.login,
                            start_time=start,
                            max_record_size=LAST_CALLED_ITEMS,
                        )
                        _LOGGER.debug(
                            "%s: Activity probe start_ms=%d records=%d",
                            self.email,
                            start,
                            len(records) if isinstance(records, list) else 0,
                        )
                        if isinstance(records, list):
                            self.account.pop("activity_429_backoff", None)
                            return records
                        self.cycle_clean = False
                        return []
                    self.cycle_clean = False
                    if (
                        self.account.get("activity_backoff_until", 0)
                        <= time.monotonic()
                    ):
                        return None
            except (AlexapyTooManyRequestsError, AlexapyConnectionError):
                self.cycle_clean = False
                return []
            except AlexapyLoginError:
                return None
