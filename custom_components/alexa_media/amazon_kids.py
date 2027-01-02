"""
Shared Amazon Kids (child mode) state for Alexa Media Player.

SPDX-License-Identifier: Apache-2.0

Polls the per-device Amazon Kids state (``isChildDirectedDevice``) and the
assigned child profile once per account, so the binary sensor, the switch and
the child select all share a single set of API calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
import logging

from alexapy import AlexaAPI, AlexapyLoginError, hide_email
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval

from .helpers import async_recover_login

_LOGGER = logging.getLogger(__name__)

KIDS_SCAN_INTERVAL = timedelta(minutes=5)
KIDS_CAPABLE_FAMILIES = {"ECHO", "ROOK", "KNIGHT", "REAVER", "MANTIS"}

# Select option used when a device is not assigned to any child.
OPTION_NONE = "None"


class AmazonKidsState:
    """Poll and cache the Amazon Kids state for a single Alexa account."""

    def __init__(self, hass, login) -> None:
        """Initialize the shared state for one account."""
        self.hass = hass
        self.login = login
        self.children: list[dict] = []
        self.devices: dict[str, dict] = {}
        self._options: dict[str, str] = {}
        self._tracked: dict[str, str] = {}
        self._serial_generations: dict[str, int] = {}
        self._listeners: list = []
        self._refresh_lock = asyncio.Lock()
        self._unsub = None
        self._refresh_tasks: set[asyncio.Task] = set()
        # None until alexapy has looked up the marketplace's parent dashboard.
        self.dashboard_available: bool | None = None
        self._dashboard_waiters: list[Callable[[], Awaitable[bool]]] = []
        self._stopped = False
        self._started = False

    @property
    def discovery_pending(self) -> bool:
        """Return whether active setup or a background refresh is pending."""
        if not self._started:
            return False
        return (
            self.dashboard_available is None
            or (self.dashboard_available is True and bool(self._dashboard_waiters))
            or any(not task.done() for task in self._refresh_tasks)
        )

    def track(self, serial: str, device_type: str) -> None:
        """Register a device to be polled."""
        self._tracked[serial] = device_type
        self.devices.setdefault(
            serial, {"kids": None, "child": None, "last_child": None}
        )

    def untrack(self, serial: str) -> None:
        """Forget a device that left the account inventory."""
        self._serial_generations[serial] = self._serial_generations.get(serial, 0) + 1
        self._tracked.pop(serial, None)
        self.devices.pop(serial, None)

    @callback
    def async_add_listener(self, update_callback) -> callable:
        """Register an entity callback; returns an unsubscribe function."""
        self._listeners.append(update_callback)

        @callback
        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def _async_notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    def state(self, serial: str) -> dict:
        """Return the cached state for a device.

        Keys: ``kids`` (bool|None), ``child`` (directedId|None, only while child
        mode is on) and ``last_child`` (the most recently seen assignment).
        """
        return self.devices.get(serial) or {
            "kids": None,
            "child": None,
            "last_child": None,
        }

    def _set_children(self, children: list[dict]) -> None:
        """Store the child profiles and rebuild the select options.

        Profiles can share a first name, can have no first name at all, and can
        even be named like the release option, so every option label is made
        unique and maps to exactly one ``directedId``.
        """
        self.children = children
        options: dict[str, str] = {}
        used = {OPTION_NONE}
        for child in children:
            directed_id = child.get("directedId")
            if not directed_id:
                continue
            base = (child.get("firstName") or "").strip() or directed_id
            label = base
            if label in used:
                label = f"{base} ({directed_id[-4:]})"
                index = 2
                while label in used:
                    label = f"{base} ({directed_id[-4:]}-{index})"
                    index += 1
            used.add(label)
            options[label] = directed_id
        self._options = options

    @property
    def child_options(self) -> list[str]:
        """Return one select option label per child profile."""
        return list(self._options)

    def child_id(self, option: str | None) -> str | None:
        """Return the directedId for a select option label."""
        if not option:
            return None
        return self._options.get(option)

    def child_option(self, directed_id: str | None) -> str | None:
        """Return the select option label for a child directedId."""
        if not directed_id:
            return None
        for label, candidate in self._options.items():
            if candidate == directed_id:
                return label
        return None

    def default_child_id(self, serial: str) -> str | None:
        """Child to assign when switching a device on.

        Prefers the current assignment, then the last one seen for that device,
        and finally the first child profile of the household. A child that no
        longer exists is skipped, unless the profile list is unavailable and the
        device assignment is all we know.
        """
        known = set(self._options.values())
        current = self.state(serial)
        for candidate in (current.get("child"), current.get("last_child")):
            if candidate and (not known or candidate in known):
                return candidate
        return next(iter(self._options.values()), None)

    async def async_add_when_dashboard(
        self, add_entities: Callable[[], Awaitable[bool]]
    ) -> bool:
        """Run ``add_entities`` once a refresh has found the parent dashboard.

        The switch and select need the dashboard, which some marketplaces such
        as amazon.nl do not have; they never get these entities. A failed DNS
        lookup at startup only delays them until a later refresh finds it.
        ``add_entities`` returns whether it succeeded; a failed add is retried
        on the next refresh. Returns False only if an immediate add failed.
        """
        self._dashboard_waiters.append(add_entities)
        if not self.dashboard_available:
            return True
        return await self._async_add_waiting()

    async def async_start(self) -> None:
        """Schedule initialization without holding up platform setup."""
        self._started = True
        only_unknown = self._unsub is not None
        if not only_unknown:
            self._unsub = async_track_time_interval(
                self.hass, self._async_interval, KIDS_SCAN_INTERVAL
            )
        self._async_schedule_refresh(only_unknown=only_unknown)

    @callback
    def _async_schedule_refresh(self, *, only_unknown: bool = False) -> asyncio.Task:
        """Track background refreshes so unload also cancels queued work."""
        task = self.hass.async_create_background_task(
            self.async_refresh(only_unknown=only_unknown),
            "alexa_media Amazon Kids refresh",
        )
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)
        return task

    @callback
    def async_stop(self) -> None:
        """Cancel the polling timer and any pending background refreshes."""
        if self._unsub:
            self._unsub()
            self._unsub = None
        for task in self._refresh_tasks:
            task.cancel()
        self._stopped = True
        self._started = False
        self._dashboard_waiters.clear()

    async def _async_interval(self, now) -> None:
        if self._unsub is not None:
            await self._async_schedule_refresh()

    async def async_refresh(self, *, only_unknown: bool = False) -> None:
        """Refresh child profiles and tracked device states.

        Refreshes are serialized: a device command refreshes right after it
        completes, and without the lock a slower poll already in flight could
        finish last and write back the assignment it read before the command.
        Starts during active polling use ``only_unknown`` to initialize devices
        without re-reading cached states or changing the polling timer.
        """
        async with self._refresh_lock:
            devices = None
            if only_unknown:
                # Recheck after waiting: another refresh may have initialized
                # these devices already. Failed reads remain eligible to retry.
                devices = {
                    serial: device_type
                    for serial, device_type in self._tracked.items()
                    if self.state(serial)["kids"] is None
                }
                if not devices:
                    return
            await self._async_refresh(devices)

    async def _async_refresh(self, devices: dict[str, str] | None = None) -> None:
        if not (self.login.status and self.login.status.get("login_successful")):
            # Waiting for a new login; reading now would only fail again.
            return
        await self._async_check_dashboard()
        await self._async_read(devices)
        self._async_notify()

    async def _async_login_works(self, ex: AlexapyLoginError) -> bool:
        """Test the login after a login error; asks for a new one if it is lost."""
        _LOGGER.debug(
            "%s: Login error while reading the Amazon Kids state: %s",
            hide_email(self.login.email),
            ex,
        )
        return await async_recover_login(self.hass, self.login)

    async def _async_read(self, devices: dict[str, str] | None = None) -> None:
        """Read the child profiles and device states; stops if the login is lost."""
        # The profiles and assignments come from the parent dashboard, which can
        # refuse a login that works elsewhere. Then it is asked once per poll.
        dashboard_refused = False
        try:
            children = await AlexaAPI.get_child_profiles(self.login)
        except AlexapyLoginError as ex:
            if not await self._async_login_works(ex):
                return
            dashboard_refused = True
        except Exception as ex:  # noqa: BLE001  pylint: disable=broad-except
            # Keep the profiles from the last successful poll; a failed fetch
            # must not empty the select or drop the switch's fallback child.
            _LOGGER.debug(
                "%s: Unable to list Amazon Kids child profiles: %s",
                hide_email(self.login.email),
                ex,
            )
        else:
            self._set_children(children or [])
        # Snapshot before any await: retirement or a re-track must invalidate
        # this read even for a serial not reached until later in the loop.
        tracked = self._tracked if devices is None else devices
        read_snapshot = [
            (serial, device_type, self._serial_generations.get(serial, 0))
            for serial, device_type in list(tracked.items())
        ]
        for serial, device_type, generation in read_snapshot:
            if (
                serial not in self._tracked
                or self._serial_generations.get(serial, 0) != generation
            ):
                continue
            previous = self.devices.get(serial) or {}
            kids = None
            try:
                kids = await AlexaAPI.get_child_mode(self.login, serial, device_type)
            except AlexapyLoginError as ex:
                if not await self._async_login_works(ex):
                    return
            except Exception as ex:  # noqa: BLE001  pylint: disable=broad-except
                _LOGGER.debug("Amazon Kids refresh failed for a device: %s", ex)
            if kids is None:
                # alexapy returns None for an unreadable state instead of
                # raising; keep the cache so one failed poll stays invisible.
                continue
            child = None
            # The assigned child is only meaningful while child mode is on.
            if kids:
                try:
                    if not dashboard_refused:
                        child = await AlexaAPI.get_device_child(
                            self.login, serial, device_type
                        )
                except AlexapyLoginError as ex:
                    if not await self._async_login_works(ex):
                        return
                    dashboard_refused = True
                except Exception as ex:  # noqa: BLE001  pylint: disable=broad-except
                    _LOGGER.debug("Amazon Kids child lookup failed: %s", ex)
                if child is None:
                    # Child mode implies an assignment, so an empty answer is
                    # a failed lookup; keep the child last seen.
                    child = previous.get("child")
            if (
                serial not in self._tracked
                or self._serial_generations.get(serial, 0) != generation
            ):
                continue
            self.devices[serial] = {
                "kids": kids,
                "child": child,
                # Remember the last assignment so switching back on restores it.
                "last_child": child or previous.get("last_child"),
            }

    async def _async_check_dashboard(self) -> None:
        """Look up the parent dashboard and add the entities waiting for it."""
        if not self.dashboard_available and not await self._async_find_dashboard():
            return
        if self._dashboard_waiters:
            await self._async_add_waiting()

    async def _async_find_dashboard(self) -> bool:
        """Ask alexapy whether the marketplace has a parent dashboard."""
        supports_child_profiles = getattr(AlexaAPI, "supports_child_profiles", None)
        try:
            if supports_child_profiles is None:
                # An alexapy older than the pinned one, as left behind until
                # Home Assistant restarts after installing the update, cannot
                # check; keep the entities as before rather than hide them.
                available = True
            else:
                # alexapy caches the DNS answer and retries a failed lookup.
                available = await supports_child_profiles(self.login)
        except Exception as ex:  # noqa: BLE001  pylint: disable=broad-except
            _LOGGER.debug(
                "%s: Unable to check for the Amazon Kids parent dashboard: %s",
                hide_email(self.login.email),
                ex,
            )
            return False
        self.dashboard_available = available
        return available

    async def _async_add_waiting(self) -> bool:
        """Add the waiting entities; keep any that fail for the next refresh."""
        waiters, self._dashboard_waiters = self._dashboard_waiters, []
        success = True
        for add_entities in waiters:
            try:
                added = await add_entities()
            except Exception:  # pylint: disable=broad-except
                # One platform failing must not stop the poll or the others.
                _LOGGER.exception("Unable to add Amazon Kids entities")
                added = False
            if not added:
                success = False
                if not self._stopped:
                    self._dashboard_waiters.append(add_entities)
        return success


def async_get_state(hass, account_dict: dict, login) -> AmazonKidsState:
    """Return (creating if needed) the shared Amazon Kids state for an account."""
    state = account_dict.get("amazon_kids")
    if state is None:
        state = AmazonKidsState(hass, login)
        account_dict["amazon_kids"] = state
    return state
