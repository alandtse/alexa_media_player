"""Select Last Called and publish consistent account transitions."""

import asyncio
import logging
import time
from typing import Literal

from alexapy import (
    AlexaAPI,
    AlexapyConnectionError,
    AlexapyLoginError,
    activity_rejection_reason,
    hide_email,
    hide_serial,
    is_voice_activity,
)
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .activity import (
    activity_key,
    activity_log_fields,
    eligible_activity,
    history_request,
    timestamp_ms,
    valid_summary,
)
from .const import DOMAIN
from .helpers import get_account_or_none, is_http2_enabled, last_called_player
from .notify import async_refresh_notify_targets

_LOGGER = logging.getLogger(__name__)
_NOTIFY_RETRY_DELAYS = (1, 2, 4)
_NOTIFY_RETRY_TIMEOUT = 10


def schedule_last_called_publication_retry(hass, account, login) -> None:
    """Retry the accepted selection without fetching or replaying activity."""
    if not account.get("last_called_notify_pending") or account.get(
        "last_called_unloading"
    ):
        return
    task = account.get("last_called_publication_task")
    if task is not None and not task.done():
        return

    async def retry():
        try:
            for delay in _NOTIFY_RETRY_DELAYS:
                await asyncio.sleep(delay)
                if (
                    account.get("last_called_unloading")
                    or account.get("login_obj") is not login
                    or get_account_or_none(
                        hass, login.email, getattr(login, "url", None)
                    )
                    is not account
                    or not account.get("last_called_notify_pending")
                ):
                    return
                try:
                    async with asyncio.timeout(_NOTIFY_RETRY_TIMEOUT):
                        await publish_last_called(
                            hass,
                            login.email,
                            account["last_called"],
                            account=account,
                            login_obj=login,
                        )
                except TimeoutError:
                    _LOGGER.debug(
                        "%s: Last Called publication retry timed out",
                        hide_email(login.email),
                    )
                if not account.get("last_called_notify_pending"):
                    return
        finally:
            if account.get("last_called_publication_task") is asyncio.current_task():
                account.pop("last_called_publication_task", None)

    account["last_called_publication_task"] = hass.async_create_background_task(
        retry(), f"{DOMAIN}_last_called_publication_{hide_email(login.email)}"
    )


def is_dnd_voice_toggle(last_called: dict) -> bool:
    summary = " ".join(((last_called.get("summary") or "").strip().lower()).split())
    response = " ".join(((last_called.get("response") or "").strip().lower()).split())

    # Normalize apostrophes (replace smart quotes with ASCII)
    summary = summary.replace("\u2019", "'").replace("\u2018", "'")
    response = response.replace("\u2019", "'").replace("\u2018", "'")

    return (
        "do not disturb" in summary
        or "won't disturb you" in response
        or "do not disturb is now off" in response
    )


async def publish_last_called(
    hass: HomeAssistant,
    email: str,
    last_called: dict,
    *,
    account: dict,
    login_obj,
) -> None:
    """Publish one account transition after writing its media-player states."""

    def account_is_live():
        return (
            get_account_or_none(hass, email, getattr(login_obj, "url", None)) is account
            and account.get("login_obj", login_obj) is login_obj
            and not account.get("last_called_unloading")
        )

    serial = last_called.get("serialNumber")
    ts = timestamp_ms(last_called.get("timestamp"))
    if not isinstance(serial, str) or not serial or ts <= 0:
        _LOGGER.debug(
            "%s: Last Called skipped: invalid identity or timestamp", hide_email(email)
        )
        return
    payload = {**last_called, "timestamp": ts}

    if not account_is_live():
        return
    async with account.setdefault("last_called_transition_lock", asyncio.Lock()):
        if not account_is_live():
            return

        previous = account.get("last_called") or {}
        previous_ts = timestamp_ms(previous.get("timestamp"))
        retry_publication = ts == previous_ts and account.get(
            "last_called_notify_pending", False
        )
        if ts < previous_ts or (ts == previous_ts and not retry_publication):
            _LOGGER.debug(
                "%s: Last Called unchanged: device=%s timestamp_ms=%d previous_ms=%d",
                hide_email(email),
                hide_serial(serial),
                ts,
                previous_ts,
            )
            return

        if retry_publication:
            # Equal timestamps retain the original selection, even on recovery.
            payload = previous
            serial = payload["serialNumber"]

        players = tuple(
            player
            for player in account.get("entities", {}).get("media_player", {}).values()
            if player is not None and player.last_called_ready
        )
        winner = last_called_player(players, serial)
        account["last_called"] = payload
        changed = [
            player
            for player in players
            if player.apply_last_called(payload, player is winner)
        ]
        for player in changed:
            player.async_write_ha_state()

        needs_notify = (
            bool(changed)
            or retry_publication
            or account.get("last_called_notify_pending", False)
        )
        if needs_notify:
            account["last_called_notify_pending"] = True
            try:
                await async_refresh_notify_targets(hass)
            except Exception as error:
                # Keep the accepted selection, but defer its public event until
                # notify registration succeeds. Last Active is independent.
                _LOGGER.warning(
                    "%s: Last Called notify refresh failed (%s); publication deferred",
                    hide_email(email),
                    type(error).__name__,
                )
                schedule_last_called_publication_retry(hass, account, login_obj)
                return
            account.pop("last_called_notify_refresh_pending", None)

        if not account_is_live():
            return
        account.pop("last_called_notify_pending", None)
        _LOGGER.debug(
            "%s: Last Called advanced: device=%s timestamp_ms=%d previous_ms=%d "
            "winner_ready=%s players_changed=%d",
            hide_email(email),
            hide_serial(serial),
            ts,
            previous_ts,
            winner is not None and winner.last_called_ready,
            len(changed),
        )
        if needs_notify and winner is not None and winner.last_called_ready:
            hass.bus.async_fire(
                "alexa_media_last_called_event",
                {
                    "last_called": winner.device_serial_number,
                    "name": winner.device_name,
                    "timestamp": ts,
                    "summary": payload.get("summary"),
                    "response": payload.get("response"),
                    "entity_id": winner.entity_id,
                },
            )
            _LOGGER.debug(
                "%s: Published alexa_media_last_called_event: device=%s timestamp_ms=%d",
                hide_email(email),
                hide_serial(winner.device_serial_number),
                ts,
            )
        else:
            _LOGGER.debug(
                "%s: Last Called event skipped: no changed ready winner",
                hide_email(email),
            )
        async_dispatcher_send(
            hass,
            f"{DOMAIN}_{hide_email(email)}"[:32],
            {"last_called_change": dict(payload)},
        )

        # The polling fallback still refreshes playback on every ready player.
        if needs_notify and not is_http2_enabled(
            hass, email, getattr(login_obj, "url", None)
        ):
            for player in players:
                if player.last_called_ready:
                    player.async_schedule_update_ha_state(force_refresh=True)


async def publish_last_active(hass, account, login, payload) -> None:
    """Advance account activity and write player state before its public event."""

    def account_is_live():
        return (
            get_account_or_none(hass, login.email, getattr(login, "url", None))
            is account
            and account.get("login_obj") is login
            and not account.get("last_called_unloading")
        )

    if not account_is_live():
        return
    async with account.setdefault("last_called_transition_lock", asyncio.Lock()):
        if not account_is_live():
            return
        previous = account.get("last_active") or {}
        previous_ts = timestamp_ms(previous.get("timestamp"))
        if payload["timestamp"] <= previous_ts:
            _LOGGER.debug(
                "%s: Last Active unchanged: device=%s timestamp_ms=%d previous_ms=%d",
                hide_email(login.email),
                hide_serial(payload["serialNumber"]),
                payload["timestamp"],
                previous_ts,
            )
            return
        account["last_active"] = dict(payload)
        players = tuple(
            player
            for player in account.get("entities", {}).get("media_player", {}).values()
            if player is not None and player.last_called_ready
        )
        winner = last_called_player(players, payload["serialNumber"])
        changed = 0
        for player in players:
            if player.apply_last_active(payload, player is winner):
                player.async_write_ha_state()
                changed += 1
        _LOGGER.debug(
            "%s: Last Active advanced: device=%s timestamp_ms=%d previous_ms=%d "
            "winner_ready=%s players_changed=%d",
            hide_email(login.email),
            hide_serial(payload["serialNumber"]),
            payload["timestamp"],
            previous_ts,
            winner is not None,
            changed,
        )
        hass.bus.async_fire(
            "alexa_media_last_active_event",
            {
                "last_active": (
                    winner.device_serial_number if winner else payload["serialNumber"]
                ),
                "name": winner.device_name if winner else None,
                "entity_id": winner.entity_id if winner else None,
                "timestamp": payload["timestamp"],
                "summary": payload["summary"],
                "response": payload["response"],
                "utterance_type": payload["utterance_type"],
            },
        )
        _LOGGER.debug(
            "%s: Published alexa_media_last_active_event: device=%s timestamp_ms=%d type=%s",
            hide_email(login.email),
            hide_serial(
                winner.device_serial_number if winner else payload["serialNumber"]
            ),
            payload["timestamp"],
            payload["utterance_type"],
        )


async def refresh_last_called(
    hass, login_obj, email, last_called=None
) -> Literal["throttled"] | None:
    """Read directly without consuming hints; signal a throttle to startup only."""
    account = get_account_or_none(hass, email, getattr(login_obj, "url", None))
    if account is None or account.get("last_called_unloading"):
        return None
    if last_called is None:
        try:
            async with history_request(hass, account, login_obj) as allowed:
                if not allowed:
                    if (
                        account.get("activity_backoff_reason") == "throttled"
                        and account.get("activity_backoff_until", 0) > time.monotonic()
                    ):
                        return "throttled"
                    return None
                last_called = await AlexaAPI.get_last_device_serial(
                    login_obj, retry_on_429=False
                )
                # AlexaPy returns None for both failure and no usable activity.
                # Only clear the streak on a confirmed usable result.
                if isinstance(last_called, dict) and valid_summary(
                    last_called.get("summary")
                ):
                    account.pop("activity_429_backoff", None)
        except AlexapyTooManyRequestsError:
            _LOGGER.debug("%s: Historical Last Called throttled", hide_email(email))
            return "throttled"
        except (
            AlexapyConnectionError,
            AlexapyLoginError,
            TypeError,
        ):
            _LOGGER.debug(
                "%s: Historical Last Called refresh failed", hide_email(email)
            )
            return None

    if not isinstance(last_called, dict) or not valid_summary(
        last_called.get("summary")
    ):
        _LOGGER.debug(
            "%s: Historical Last Called skipped: no usable summary", hide_email(email)
        )
        return None
    _LOGGER.debug(
        "%s: Historical Last Called candidate: device=%s timestamp_ms=%d",
        hide_email(email),
        (
            hide_serial(last_called.get("serialNumber"))
            if isinstance(last_called.get("serialNumber"), str)
            else ""
        ),
        timestamp_ms(last_called.get("timestamp")),
    )
    await publish_last_called(
        hass, email, last_called, account=account, login_obj=login_obj
    )
    if (
        get_account_or_none(hass, email, getattr(login_obj, "url", None)) is account
        and account.get("login_obj") is login_obj
        and not account.get("last_called_unloading")
        and (refresh_dnd := account.get("refresh_dnd_for_last_called"))
    ):
        await refresh_dnd(login_obj, last_called)

    return None


async def publish_activity(hass, account, login, records, update_dnd_state) -> bool:
    """Publish individual events, then advance each eligible account selection."""
    if account.get("last_called_unloading") or account.get("login_obj") is not login:
        return False
    seen = account.setdefault("published_activity", set())
    found = []
    for record in records:
        if (payload := eligible_activity(record)) is None:
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "%s: Activity publication rejected: device=%s timestamp_ms=%d type=%s reason=%s",
                    hide_email(login.email),
                    *activity_log_fields(record),
                    activity_rejection_reason(record),
                )
            continue
        key = activity_key(record, payload)
        if key not in seen:
            seen.add(key)
            found.append((payload, is_voice_activity(record)))
        else:
            _LOGGER.debug(
                "%s: Activity publication deduplicated: device=%s timestamp_ms=%d type=%s",
                hide_email(login.email),
                hide_serial(payload["serialNumber"]),
                payload["timestamp"],
                payload["utterance_type"],
            )
    if not found:
        return False
    found.sort(key=lambda pair: pair[0]["timestamp"])
    # Retain deduplication across overlapping pages, retries, and worker
    # replacement. A pending hint can outlive the normal window during
    # throttling, so keep its reachable keys until that hint is retired.
    cutoff = max(key[1] for key in seen) - 120_000
    worker = account.get("activity_worker")
    seen.difference_update(
        {
            key
            for key in seen
            if key[1] < cutoff
            and (worker is None or not worker.can_match_activity_key(key))
        }
    )
    players = tuple(
        player
        for player in account.get("entities", {}).get("media_player", {}).values()
        if player is not None
    )
    voices = []
    for payload, is_voice in found:
        event = payload.copy()
        event["serial"] = event.pop("serialNumber")
        player = last_called_player(players, event["serial"])
        event["entity_id"] = getattr(player, "entity_id", None)
        hass.bus.async_fire("alexa_media_activity", event)
        _LOGGER.debug(
            "%s: Published alexa_media_activity: device=%s timestamp_ms=%d type=%s resolved=%s",
            hide_email(login.email),
            hide_serial(event["serial"]),
            event["timestamp"],
            event["utterance_type"],
            player is not None,
        )
        if is_voice:
            # Preserve the legacy Voice Command event schema.
            voice = dict(event)
            voice.pop("utterance_type")
            hass.bus.async_fire("alexa_media_voice_command", voice)
            _LOGGER.debug(
                "%s: Published alexa_media_voice_command: device=%s timestamp_ms=%d",
                hide_email(login.email),
                hide_serial(event["serial"]),
                event["timestamp"],
            )
            voices.append(
                {
                    key: value
                    for key, value in payload.items()
                    if key != "utterance_type"
                }
            )
    if voices:
        await publish_last_called(
            hass, login.email, voices[-1], account=account, login_obj=login
        )
    else:
        _LOGGER.debug(
            "%s: Last Called unchanged: no eligible voice activity",
            hide_email(login.email),
        )
    await publish_last_active(hass, account, login, found[-1][0])
    if any(is_dnd_voice_toggle(voice) for voice in voices):
        if (
            not account.get("last_called_unloading")
            and account.get("login_obj") is login
        ):
            await update_dnd_state(login)
    return True
