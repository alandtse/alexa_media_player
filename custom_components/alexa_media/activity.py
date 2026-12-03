"""Acquire account activity from Alexa's recent voice history."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import random
import time

from alexapy import AlexaAPI, AlexapyConnectionError, AlexapyLoginError, hide_email
from alexapy.errors import AlexapyTooManyRequestsError

from .const import (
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
    LAST_CALLED_SUCCESS_PACE_S,
)
from .helpers import report_relogin_required

_LOGGER = logging.getLogger(__name__)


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
    async with account.setdefault("last_called_api_lock", asyncio.Lock()):
        allowed = (
            not account.get("last_called_unloading")
            and account.get("login_obj", login) is login
            and network_allowed(login)
            and time.monotonic() >= account.get("activity_backoff_until", 0)
        )
        try:
            yield allowed
        except AlexapyTooManyRequestsError:
            previous = account.get("activity_429_backoff", 0)
            backoff = min(
                max(
                    previous * 2,
                    LAST_CALLED_429_BACKOFF_INITIAL_S,
                    random.uniform(30, 63),  # nosec B311
                ),
                LAST_CALLED_429_BACKOFF_MAX_S,
            )
            account["activity_429_backoff"] = backoff
            account["activity_backoff_until"] = (
                time.monotonic()
                + backoff
                + random.uniform(0, min(5, backoff * 0.1))  # nosec B311
            )
            raise
        except AlexapyLoginError:
            account["activity_backoff_until"] = (
                time.monotonic() + LAST_CALLED_LOGIN_BACKOFF_S
            )
            report_relogin_required(hass, login, login.email)
            raise
        except AlexapyConnectionError:
            account["activity_backoff_until"] = (
                time.monotonic() + LAST_CALLED_CONN_BACKOFF_S
            )
            raise
        else:
            if allowed:
                account.pop("activity_429_backoff", None)


class ActivityWorker:
    """Coalesce account hints and probe one RVH page per attempt."""

    def __init__(self, hass, account, login, publish):
        self.hass = hass
        self.account = account
        self.login = login
        self.publish = publish
        self.pending: int | None = None
        self.task: asyncio.Task | None = None
        self.next_probe = 0.0
        self.volumes: dict[str, int] = {}
        self.equalizers: dict[str, tuple[tuple, int]] = {}

    def observe_volume(self, serial: str, timestamp: int | None) -> None:
        """A lone volume push is insufficient evidence of account activity."""
        now = int(time.monotonic() * 1000)
        equalizer = self.equalizers.get(serial)
        if equalizer and now - equalizer[1] < LAST_CALLED_COALESCE_WINDOW_MS:
            self.hint(timestamp)
        self.volumes[serial] = now

    def observe_equalizer(
        self, serial: str, payload: dict, timestamp: int | None
    ) -> None:
        """Recognize repeated equalizer state or a nearby volume push."""
        now = int(time.monotonic() * 1000)
        settings = tuple(payload.get(key) for key in ("bass", "treble", "midrange"))
        previous = self.equalizers.get(serial)
        volume = self.volumes.get(serial)
        if (previous and previous[0] == settings) or (
            volume is not None and now - volume < LAST_CALLED_COALESCE_WINDOW_MS
        ):
            self.hint(timestamp)
        self.equalizers[serial] = (settings, now)

    def hint(self, timestamp: int | None) -> None:
        """Schedule a probe for the earliest pending hint in this burst."""
        if self.account.get("last_called_unloading"):
            return
        timestamp = timestamp or int(time.time() * 1000)
        self.pending = (
            timestamp if self.pending is None else min(self.pending, timestamp)
        )
        if self.task is None or self.task.done():
            self.task = self.hass.async_create_background_task(
                self.run(), f"alexa_media.activity.{hide_email(self.login.email)}"
            )

    async def run(self) -> None:
        """Drain snapshots without consuming hints received during an attempt."""
        while self.pending is not None:
            await asyncio.sleep(LAST_CALLED_DEBOUNCE_S)
            await asyncio.sleep(max(0, self.next_probe - time.monotonic()))
            earliest, self.pending = self.pending, None
            try:
                await self.probe(max(0, earliest - LAST_CALLED_LOOKBACK_MS))
            except Exception:
                _LOGGER.exception(
                    "%s: Activity probe failed", hide_email(self.login.email)
                )

    async def probe(self, start: int) -> None:
        """Retry a burst within a fixed budget, including throttled attempts."""
        for attempt in range(LAST_CALLED_RETRY_LIMIT + 1):
            if attempt:
                await asyncio.sleep(LAST_CALLED_RETRY_DELAY_S)
            while True:
                delay = self.account.get("activity_backoff_until", 0) - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                try:
                    async with history_request(
                        self.hass, self.account, self.login
                    ) as allowed:
                        if allowed:
                            records = await AlexaAPI.get_customer_history_records(
                                self.login,
                                start_time=start,
                                max_record_size=LAST_CALLED_ITEMS,
                            )
                            break
                        if (
                            self.account.get("activity_backoff_until", 0)
                            <= time.monotonic()
                        ):
                            return
                except (AlexapyTooManyRequestsError, AlexapyConnectionError):
                    records = None
                    break
                except (AlexapyLoginError, TypeError):
                    _LOGGER.debug(
                        "%s: Activity request failed",
                        hide_email(self.login.email),
                        exc_info=True,
                    )
                    return

            if isinstance(records, list) and await self.publish(records, start):
                self.next_probe = time.monotonic() + LAST_CALLED_SUCCESS_PACE_S
                return
