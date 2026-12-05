"""Select Last Called and publish consistent account transitions."""

import asyncio
import logging
import time

from alexapy import AlexaAPI, AlexapyConnectionError, AlexapyLoginError, hide_email
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .activity import history_request
from .const import DATA_ALEXAMEDIA, DOMAIN, LAST_CALLED_LOOKBACK_MS
from .helpers import is_http2_enabled, last_called_player
from .notify import async_refresh_notify_targets

_LOGGER = logging.getLogger(__name__)


def valid_summary(summary: object) -> bool:
    """Return True if summary looks like a real spoken utterance."""
    if not isinstance(summary, str):
        return False
    summary = summary.strip()
    return bool(summary) and any(ch.isalnum() for ch in summary)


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
    force: bool = False,
    *,
    account: dict,
    login_obj,
) -> None:
    """Publish one account transition after writing its media-player states."""

    def account_is_live():
        accounts = hass.data.get(DATA_ALEXAMEDIA, {}).get("accounts", {})
        return (
            accounts.get(email) is account
            and account.get("login_obj", login_obj) is login_obj
            and not account.get("last_called_unloading")
        )

    serial = last_called.get("serialNumber")
    ts = timestamp_ms(last_called.get("timestamp"))
    if not isinstance(serial, str) or not serial or ts <= 0:
        return
    payload = {**last_called, "timestamp": ts}

    if not account_is_live():
        return
    async with account.setdefault("last_called_transition_lock", asyncio.Lock()):
        if not account_is_live():
            return

        prev = account.get("last_called") or {}
        prev_ts = prev.get("timestamp") or 0
        if ts < prev_ts:
            if force:
                async_dispatcher_send(
                    hass,
                    f"{DOMAIN}_{hide_email(email)}"[:32],
                    {"last_called_change": dict(prev)},
                )
            return

        players = tuple(
            player
            for player in account.get("entities", {}).get("media_player", {}).values()
            if player is not None and player.last_called_ready
        )
        winner = last_called_player(players, serial)
        seen_serials = (
            account.get("last_called_serials_at_timestamp", {prev.get("serialNumber")})
            if ts == prev_ts
            else set()
        )
        signal = f"{DOMAIN}_{hide_email(email)}"[0:32]
        if serial in seen_serials or (
            winner is not None
            and any(
                last_called_player(players, seen) is winner for seen in seen_serials
            )
        ):
            if force:
                async_dispatcher_send(hass, signal, {"last_called_change": dict(prev)})
            return

        account["last_called"] = payload
        account["last_called_serials_at_timestamp"] = seen_serials | {serial}
        changed = [
            player
            for player in players
            if player.apply_last_called(payload, player is winner)
        ]
        for player in changed:
            player.async_write_ha_state()

        if changed:
            await async_refresh_notify_targets(hass)

        if not account_is_live():
            return
        if winner is not None and winner.last_called_ready:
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
        async_dispatcher_send(hass, signal, {"last_called_change": dict(payload)})

        # The polling fallback still refreshes playback on every ready player.
        if not is_http2_enabled(hass, email):
            for player in players:
                if player.last_called_ready:
                    player.async_schedule_update_ha_state(force_refresh=True)


async def refresh_last_called(hass, login_obj, email, last_called=None, force=False):
    """Read historical Last Called directly, without consuming activity hints."""
    account = hass.data.get(DATA_ALEXAMEDIA, {}).get("accounts", {}).get(email)
    if account is None or account.get("last_called_unloading"):
        return
    if last_called is None:
        try:
            async with history_request(hass, account, login_obj) as allowed:
                if not allowed:
                    return
                last_called = await AlexaAPI.get_last_device_serial(login_obj)
        except (AlexapyTooManyRequestsError, AlexapyConnectionError, AlexapyLoginError):
            _LOGGER.debug(
                "%s: Historical Last Called refresh failed", hide_email(email)
            )
            return

    if not isinstance(last_called, dict) or not valid_summary(
        last_called.get("summary")
    ):
        return
    if not force:
        ts = timestamp_ms(last_called.get("timestamp"))
        account["activity_floor"] = max(account.get("activity_floor", 0), ts)
    await publish_last_called(
        hass, email, last_called, force, account=account, login_obj=login_obj
    )


def timestamp_ms(value):
    """Normalize Alexa timestamps for comparison and publication."""
    try:
        ts = int(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0
    return ts * 1000 if 0 < ts < 10_000_000_000 else ts


async def publish_activity(hass, account, login, records, start, serials):
    """Emit each eligible command once and update Last Called from the newest."""
    if account.get("last_called_unloading") or account.get("login_obj") is not login:
        return False
    players = tuple(
        player
        for player in account.get("entities", {}).get("media_player", {}).values()
        if player is not None
    )
    seen = account.setdefault("activity_seen", set())
    # Keep dedupe keys across overlapping and out-of-order windows.
    cutoff = int(time.time() * 1000) - 2 * LAST_CALLED_LOOKBACK_MS
    expired = {key for key in seen if key[1] < min(start, cutoff)}
    seen.difference_update(expired)
    if expired:
        account["activity_floor"] = max(
            account.get("activity_floor", 0), max(ts for _, ts in expired)
        )
    floor = account.get("activity_floor", 0)
    found = []
    stale = duplicates = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        serial = record.get("deviceSerialNumber")
        description = record.get("description")
        summary = description.get("summary") if isinstance(description, dict) else None
        if (
            not isinstance(serial, str)
            or serial not in serials
            or not valid_summary(summary)
        ):
            continue
        # AlexaPy supplies transcript normalization and its baseline activity predicate.
        # AMP also excludes timeout and wake-word-only records.
        if not AlexaAPI._is_usable_history_activity(record) or record.get(
            "utteranceType"
        ) in ("ASR_TIMEOUT", "WAKE_WORD_ONLY"):
            continue
        ts = timestamp_ms(record.get("creationTimestamp"))
        key = (serial, ts)
        if ts < start or ts <= floor:
            stale += 1
            continue
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        found.append(
            {
                "serial": serial,
                "timestamp": ts,
                "summary": summary.strip(),
                "response": str(record.get("alexaResponse") or "").strip() or None,
            }
        )

    _LOGGER.debug(
        "%s: Activity selection: normalized=%d eligible=%d stale=%d duplicates=%d",
        hide_email(login.email),
        len(records),
        len(found),
        stale,
        duplicates,
    )
    if not found:
        return False
    found.sort(key=lambda record: record["timestamp"])
    for voice in found:
        player = last_called_player(players, voice["serial"])
        hass.bus.async_fire(
            "alexa_media_voice_command",
            {**voice, "entity_id": getattr(player, "entity_id", None)},
        )
    winner = found[-1].copy()
    winner["serialNumber"] = winner.pop("serial")
    await publish_last_called(
        hass, login.email, winner, account=account, login_obj=login
    )
    return winner
