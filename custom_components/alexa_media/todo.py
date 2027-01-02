"""
Alexa shopping and to-do lists for Alexa Media Player.

SPDX-License-Identifier: Apache-2.0

Each list of the Alexa account (the shopping list, the to-do list and custom
lists) becomes a to-do list entity on the virtual Alexa Account device, with a
diagnostic "last read" sensor that is disabled by default. One
coordinator per account reads the lists and their items through the Alexa list
API of AlexaPy. Alexa announces list changes through the HTTP2 push
connection, which requests a refresh; polling only reconciles missed events.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import time
from typing import Any, NoReturn

from aiohttp import ClientError
from alexapy import AlexaAPI, hide_email
from alexapy.const import LIST_MARKETPLACE_IDS
from alexapy.errors import AlexapyError, AlexapyLoginError
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.const import CONF_EMAIL, CONF_URL, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from . import account_device_identifier
from .const import DOMAIN
from .helpers import (
    get_account_for_entry_or_email,
    is_http2_enabled,
    report_relogin_required,
)
from .todo_order import TodoOrder

_LOGGER = logging.getLogger(__name__)

# Writes need the version of the last read, so they run one at a time.
PARALLEL_UPDATES = 1

# Alexa pushes list changes over HTTP2; polling only catches missed events.
LISTS_SCAN_INTERVAL = timedelta(minutes=15)
LISTS_SCAN_INTERVAL_WITHOUT_PUSH = timedelta(minutes=5)
LISTS_SCAN_INTERVAL_DISABLED = timedelta(hours=1)
# Coalesce the burst of push events that one spoken request can cause.
LISTS_REFRESH_COOLDOWN = 3.0
# Seconds a renewal of the OAuth access token may take (it holds the OAuth lock)
TOKEN_RENEWAL_TIMEOUT = 30

# The account dict key of the coordinator; the HTTP2 push handler refreshes it.
ACCOUNT_KEY = "alexa_lists"
# The shopping list and the to-do list have translated names. The English
# names of strings.json are the fallback while the translation files, which
# Lokalise builds, do not hold them yet; the entity IDs come from them.
LIST_DESCRIPTIONS = {
    "SHOP": EntityDescription(
        key="shopping_list", translation_key="shopping_list", name="Shopping list"
    ),
    "TODO": EntityDescription(
        key="to_do_list", translation_key="to_do_list", name="To-do list"
    ),
}

ITEM_COMPLETE = "COMPLETE"
# State attributes of a list's "last read" sensor, whose state is when its items
# were last read completely: how many items that read returned, and whether it
# left older completed items unread.
ATTR_LAST_READ_ITEMS = "last_read_items"
ATTR_OLDER_COMPLETED_UNREAD = "older_completed_unread"
# The largest page the list API returns.
ITEMS_PAGE_SIZE = 100
# The account setup does not wait for the first read of the lists. A failed
# first read is retried after these delays (seconds); then polling takes over.
LISTS_DISCOVERY_RETRY_DELAYS = (30, 60, 120)


@dataclass(frozen=True)
class AlexaList:
    """One Alexa list and its items, keyed by item ID.

    ``items`` is None while the items of the list could not be read yet.
    ``older_completed`` is True when the last read stopped before older
    completed items, which the entity does not show. ``confirmed`` is False
    while ``items`` are cached ones that the last read could not confirm.
    ``read_at`` is when the items were last read completely, which a failed
    read leaves as it is.
    """

    list_id: str
    list_type: str
    name: str | None
    items: dict[str, dict[str, Any]] | None
    older_completed: bool = False
    confirmed: bool = True
    read_at: datetime | None = None


def _unique_id(config_entry, list_id: str) -> str:
    """Return the unique ID of the entity of one list."""
    return f"{config_entry.entry_id}_list_{list_id}"


def _has_list_api(url: str) -> bool:
    """Return whether AlexaPy has the list API for the marketplace of a login."""
    # AlexaPy accepts the legacy Mexico domain as an alias.
    return ("amazon.com.mx" if url == "amazon.mx" else url) in LIST_MARKETPLACE_IDS


def _is_active(record: dict[str, Any]) -> bool:
    """Skip lists that were archived in the Alexa app."""
    return record.get("listStatus") != "ARCHIVED"


def _active_item_ids(items: dict[str, dict[str, Any]]) -> list[str]:
    """Return active items in the order Alexa supplied."""
    return [
        uid for uid, item in items.items() if item.get("itemStatus") != ITEM_COMPLETE
    ]


def _version(record: dict[str, Any], action: str) -> str | int:
    """Return the item version of the last read, which every write needs."""
    version = record.get("version")
    if (
        isinstance(version, bool)
        or not isinstance(version, (str, int))
        or (isinstance(version, str) and not version.strip())
    ):
        raise HomeAssistantError(
            f"Unable to {action}: Alexa returned the item without a version"
        )
    return version


def _access_token_usable(login) -> bool:
    """Return whether the login holds an OAuth access token that has not run out.

    The list API refuses the request without one ("List API requires an active
    OAuth session"), even when the cookies of the login are still valid.
    """
    token = getattr(login, "access_token", None)
    expires = getattr(login, "expires_in", None)
    if not isinstance(token, str) or not token:
        return False
    return not (
        isinstance(expires, (int, float))
        and not isinstance(expires, bool)
        and expires
        and expires <= time.time()
    )


def _login_blocked(login) -> bool:
    """AlexaPy rejects list calls locally after a 401 until validation succeeds."""
    status = getattr(login, "status", None)
    return bool(status and not status.get("login_successful"))


def list_request_token(login) -> str | None:
    """Snapshot the token before each call, or None for a local rejection."""
    return (
        getattr(login, "access_token", None)
        if _access_token_usable(login) and not _login_blocked(login)
        else None
    )


def _token_replaces(login, rejected: str | None) -> bool:
    """Return whether the login holds a usable access token other than the refused one."""
    return (
        _access_token_usable(login) and getattr(login, "access_token", None) != rejected
    )


# How far ahead AlexaPy sets _oauth_retry_at after a successful cookie login.
# A failed refresh sets it 15 minutes ahead, so more than this left means a
# refresh failed.
_LOGIN_RETRY_SECONDS = 60


async def _async_renew_access_token(login, rejected: str | None) -> bool:
    """Replace the access token the list API refused, under the login's OAuth lock.

    The list API also refuses a token that has not run out yet, so the refused
    token is renewed whatever its expiry says. test_loggedin() holds the OAuth
    lock while it validates a copy of the login and then adopts the copy's OAuth
    state; a renewal outside the lock could be overwritten by such a copy with
    the old token. Under the lock the token is checked again: another request
    may have replaced it in the meantime. Waiting for the lock and the renewal
    together are bounded, so neither can hold up the read or the write for long.

    Return whether the login now holds a usable token other than the refused one.
    """
    if not getattr(login, "refresh_token", None):
        return False
    lock = getattr(login, "_oauth_lock", None)  # pylint: disable=protected-access
    async with asyncio.timeout(TOKEN_RENEWAL_TIMEOUT):
        async with lock if isinstance(lock, asyncio.Lock) else contextlib.nullcontext():
            if _token_replaces(login, rejected):
                return True
            # An expired token may be renewed with the same value. Check
            # expiry under the lock in case it elapsed while waiting.
            if not _access_token_usable(login):
                rejected = None
            await login.refresh_access_token()
    return _token_replaces(login, rejected)


async def async_renew_refused_token(login, rejected: str | None) -> bool:
    """Test the login and renew the access token the list API refused.

    For a list request made without a list coordinator (Alexa lists turned
    off): like AlexaListsCoordinator.async_report_login_error, the login is
    tested first, and the refused token renewed when the test leaves it. Return
    whether the login now holds a usable token other than the refused one.
    """
    try:
        if not await login.test_loggedin():
            return False
        if _token_replaces(login, rejected):
            return True
        return await _async_renew_access_token(login, rejected)
    except (
        AlexapyError,
        ClientError,
        TimeoutError,
        ValueError,
        TypeError,
        AttributeError,
    ) as err:
        # Not every renewal failure is wrapped by AlexaPy; see
        # AlexaListsCoordinator.async_report_login_error.
        _LOGGER.debug("Unable to renew the refused access token: %s", err)
        return False


class AlexaListsCoordinator(DataUpdateCoordinator[dict[str, AlexaList]]):
    """Read the lists of one Alexa account and their items."""

    def __init__(
        self, hass: HomeAssistant, config_entry, order: TodoOrder | None = None
    ) -> None:
        """Initialize the coordinator of one account."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} lists",
            config_entry=config_entry,
            update_interval=LISTS_SCAN_INTERVAL,
        )
        self.email: str = config_entry.data[CONF_EMAIL]
        self.order = order or TodoOrder(hass, config_entry.entry_id)
        # True once the account turned out to have no list API (marketplace).
        self.unsupported = False
        self._fetch_lock = asyncio.Lock()
        # Set while an authentication failure of the list API is reported.
        self._auth_generation = 0
        self._relogin_reported = False
        self._renewed_token: str | None = None
        # Set when the list API refuses the login for the items of a list.
        self._item_read_refused = False
        # The renewal before the first read is tried once per setup.
        self._early_renewal_tried = False
        # A requested read that has not started yet, and the task that runs it.
        self._read_requested = False
        self._request_task: asyncio.Task | None = None

    @property
    def login(self):
        """Return the current login of the account, which a relogin replaces."""
        try:
            account = get_account_for_entry_or_email(self.hass, self.config_entry)
        except KeyError as err:
            raise HomeAssistantError("The Alexa account is not loaded") from err
        login = account.get("login_obj") if account is not None else None
        if login is None:
            raise HomeAssistantError("The Alexa account is not loaded")
        return login

    def _wanted(self, list_id: str) -> bool:
        """Read items only for lists whose entity is not disabled."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "todo", DOMAIN, _unique_id(self.config_entry, list_id)
        )
        if entity_id is None:
            return True
        entry = registry.async_get(entity_id)
        return entry is None or entry.disabled_by is None

    async def _async_update_data(self) -> dict[str, AlexaList]:
        """Read all lists, keeping the last good items of a list on failure."""
        async with self._fetch_lock:
            try:
                login = self.login
            except HomeAssistantError as err:
                return self._keep_or_fail(str(err))
            if not _has_list_api(login.url):
                _LOGGER.debug(
                    "%s: Alexa lists are not supported on %s",
                    hide_email(self.email),
                    login.url,
                )
                self.unsupported = True
                return {}
            # Before the read, so a failed read also sets the next poll.
            self._set_interval(self.data)
            if self.data is None:
                await self._async_renew_expired_token(login)
            generation = self._auth_generation
            records: Any = None
            for attempt in range(2):
                rejected = list_request_token(login)
                try:
                    records = await AlexaAPI.get_lists(login)
                    break
                except AlexapyLoginError as err:
                    # A renewed token is retried at once; a second refusal
                    # reports a relogin right away instead of waiting for
                    # the next poll, when the renewed token has run out.
                    if (
                        await self.async_report_login_error(login, rejected)
                        and attempt == 0
                    ):
                        continue
                    return self._keep_or_fail(f"Unable to read the Alexa lists: {err}")
                except (AlexapyError, ClientError, ValueError) as err:
                    # ValueError: AlexaPy rejected the account's retail endpoints.
                    return self._keep_or_fail(f"Unable to read the Alexa lists: {err}")
            if not isinstance(records, list):
                return self._keep_or_fail("Alexa returned no list data")

            self._item_read_refused = False
            requested = succeeded = 0
            previous = self.data or {}
            lists: dict[str, AlexaList] = {}
            for record in records:
                if not _is_active(record):
                    continue
                list_id = record["listId"]
                old = previous.get(list_id)
                items, older_completed, confirmed = (
                    (old.items, old.older_completed, old.confirmed)
                    if old
                    else (None, False, True)
                )
                read_at = old.read_at if old else None
                if self._wanted(list_id):
                    requested += 1
                    items, older_completed, confirmed = await self._read_items(
                        list_id, old
                    )
                    if confirmed:
                        succeeded += 1
                        read_at = dt_util.utcnow()
                    if confirmed and items is not None:
                        await self._reconcile_order(list_id, items)
                lists[list_id] = AlexaList(
                    list_id=list_id,
                    list_type=str(record.get("listType") or ""),
                    name=record.get("listName") or None,
                    items=items,
                    older_completed=older_completed,
                    confirmed=confirmed,
                    read_at=read_at,
                )
            # An item read that fails for another reason ends the episode too, or
            # the next expired login would not be reported.
            if (
                not self._item_read_refused
                and generation == self._auth_generation
                and self._is_current_login(login)
            ):
                self.reset_login_error()
            # This read may have found a new list or the first lists.
            self._set_interval(lists)
            if requested and not succeeded:
                # UpdateFailed normally retains the previous inventory. Discovery
                # succeeded here, so publish the new inventory with cached items.
                self.data = lists
                # Home Assistant skips listeners on consecutive failures.
                if not self.last_update_success:
                    self.async_update_listeners()
                raise UpdateFailed("Unable to read items from any requested Alexa list")
        return lists

    async def _async_renew_expired_token(self, login) -> None:
        """Renew an access token that has run out before the first read.

        After a restart the access token saved with the entry has often run
        out, and AlexaPy refuses the list API without sending anything. With no
        lists read yet, that failure is logged as an error and the lists wait
        for a retry. Renewing first spares both. A failed renewal is left to
        the read, which reports it as before; later reads keep the cached lists
        and renew a refused token when it is refused. It is tried once per setup,
        not while AlexaPy's backoff after a failed refresh runs, and not after a
        relogin was reported.
        """
        if (
            self._early_renewal_tried
            # Once a relogin is reported, the account's handler recovers it.
            or self._relogin_reported
            or _access_token_usable(login)
            or not getattr(login, "refresh_token", None)
        ):
            return
        # AlexaPy waits 15 minutes after a failed refresh before it tries
        # again, and so does this renewal. A cookie login also sets the same
        # timer, 60 seconds ahead; that is no failure, so it doesn't hold the
        # renewal back.
        retry_at = getattr(login, "_oauth_retry_at", 0)
        if (
            isinstance(retry_at, (int, float))
            and retry_at - time.monotonic() > _LOGIN_RETRY_SECONDS
        ):
            return
        self._early_renewal_tried = True
        try:
            renewed = await _async_renew_access_token(login, None)
        except (
            AlexapyError,
            ClientError,
            TimeoutError,
            ValueError,
            TypeError,
            AttributeError,
        ) as err:
            renewed = False
            _LOGGER.debug(
                "%s: Unable to renew the expired access token: %s",
                hide_email(self.email),
                err,
            )
        if renewed and self._is_current_login(login):
            self._renewed_token = getattr(login, "access_token", None)
            _LOGGER.debug(
                "%s: Renewed the expired access token before reading the lists",
                hide_email(self.email),
            )

    def _keep_or_fail(self, message: str) -> NoReturn:
        """Fail the update, keeping the cached lists for the next success.

        Raising keeps the cached data in ``self.data`` while marking the
        update unsuccessful, so a failed read is not reported as a success.
        """
        if self.data is not None:
            self.data = {
                key: replace(value, confirmed=False) for key, value in self.data.items()
            }
            _LOGGER.debug(
                "%s: %s; keeping the cached lists", hide_email(self.email), message
            )
        raise UpdateFailed(message)

    async def _reconcile_order(
        self, list_id: str, items: dict[str, dict[str, Any]]
    ) -> None:
        """Reconcile only a confirmed read; a storage failure must not lose items."""
        try:
            await self.order.async_reconcile(list_id, _active_item_ids(items))
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("Unable to save the local Alexa list order: %s", err)

    async def _read_items(
        self, list_id: str, cached: AlexaList | None
    ) -> tuple[dict[str, dict[str, Any]] | None, bool, bool]:
        """Read the items of one list, or return the cached items on failure.

        Returns the items, whether older completed items were left unread and
        whether this read confirmed the items (False for cached ones).
        """
        kept = (
            (cached.items, cached.older_completed, False)
            if cached
            else (
                None,
                False,
                False,
            )
        )
        login = None
        try:
            login = self.login
            result = await self._read_item_pages(login, list_id)
        except AlexapyLoginError as err:
            self._item_read_refused = True
            _LOGGER.debug(
                "%s: Unable to read the items of Alexa list %s: %s",
                hide_email(self.email),
                list_id,
                err,
            )
            return kept
        except (AlexapyError, ClientError, HomeAssistantError, ValueError) as err:
            _LOGGER.debug(
                "%s: Unable to read the items of Alexa list %s: %s",
                hide_email(self.email),
                list_id,
                err,
            )
            return kept
        return kept if result is None else (*result, True)

    async def _read_item_pages(
        self, login, list_id: str, *, retry: bool = True
    ) -> tuple[dict[str, dict[str, Any]], bool] | None:
        """Read the open items of a list and the completed items next to them.

        Alexa returns the open items first and keeps every completed item, so a
        long-used shopping list can hold thousands of them. Paging stops after
        the first page that holds only completed items. Returns the items and
        whether older completed items were left unread, or None for a
        malformed page, which keeps the cached items.
        """
        items: dict[str, dict[str, Any]] = {}
        token: str | None = None
        seen: set[str] = set()
        while True:
            rejected = list_request_token(login)
            try:
                page = await AlexaAPI.get_list_items_page(
                    login, list_id, limit=ITEMS_PAGE_SIZE, next_token=token
                )
            except AlexapyLoginError:
                if await self.async_report_login_error(login, rejected) and retry:
                    return await self._read_item_pages(login, list_id, retry=False)
                raise
            records = page.get("itemInfoList") if isinstance(page, dict) else None
            if not isinstance(records, list) or not all(
                isinstance(record, dict)
                and isinstance(record.get("itemId"), str)
                and record["itemId"].strip()
                for record in records
            ):
                return None
            items.update((record["itemId"], record) for record in records)
            token = page.get("nextToken")
            if token is None or (isinstance(token, str) and not token):
                return items, False
            # A malformed or repeated token makes the whole response malformed,
            # even on the last page this read uses.
            if not isinstance(token, str) or token in seen:
                return None
            if records and all(
                record.get("itemStatus") == ITEM_COMPLETE for record in records
            ):
                return items, True
            seen.add(token)

    def reset_login_error(self) -> None:
        """End the list authentication episode after recovery."""
        self._auth_generation += 1
        self._relogin_reported = False
        self._renewed_token = None

    async def async_report_login_error(self, login, rejected=...) -> bool:
        """Validate a refused login and authorize at most one retry of a read.

        AlexaPy can replace the token during discovery or while waiting for
        its OAuth lock. A different usable token warrants a bounded retry,
        not renewal of a token the request may never have used.
        """
        if login is None or not self._is_current_login(login):
            return False
        if rejected is ...:
            rejected = list_request_token(login)
        generation = self._auth_generation
        already_reported = self._relogin_reported
        if not _login_blocked(login):
            if _token_replaces(login, rejected):
                return True
            if already_reported and _access_token_usable(login):
                return False
        before_validation = getattr(login, "access_token", None)
        replaced = False
        try:
            logged_in = await login.test_loggedin()
            if generation != self._auth_generation or not self._is_current_login(login):
                return False
            if logged_in and not _login_blocked(login):
                if _token_replaces(login, rejected):
                    if _token_replaces(login, before_validation):
                        self._renewed_token = login.access_token
                    return True
                if already_reported and _access_token_usable(login):
                    return False
                if (
                    rejected is None
                    or rejected != self._renewed_token
                    or not _access_token_usable(login)
                ):
                    replaced = await _async_renew_access_token(login, rejected)
        except (
            AlexapyError,
            ClientError,
            TimeoutError,
            ValueError,
            TypeError,
            AttributeError,
        ) as err:
            # AlexaPy does not wrap every renewal failure: a request timeout,
            # a closed session (ValueError), an answer without a usable
            # expires_in (TypeError/ValueError) or an answer that is not a
            # JSON object (AttributeError) count as a failed renewal.
            _LOGGER.debug(
                "%s: Unable to test the login or renew the access token: %s",
                hide_email(self.email),
                err,
            )
        if generation != self._auth_generation or not self._is_current_login(login):
            return False
        if replaced and not _login_blocked(login):
            self._renewed_token = getattr(login, "access_token", None)
            return True
        if already_reported:
            return False
        if report_relogin_required(self.hass, login, self.email, require_status=False):
            self._auth_generation += 1
            self._relogin_reported = True
        return False

    def _is_current_login(self, login) -> bool:
        """Return whether ``login`` is still the account's current login."""
        try:
            return self.login is login
        except HomeAssistantError:
            return False

    def _set_interval(self, lists: dict[str, AlexaList] | None = None) -> None:
        """Poll less often with HTTP2 push or when all lists are disabled."""
        if lists and not any(self._wanted(list_id) for list_id in lists):
            self.update_interval = LISTS_SCAN_INTERVAL_DISABLED
            return
        self.update_interval = (
            LISTS_SCAN_INTERVAL
            if is_http2_enabled(
                self.hass, self.email, self.config_entry.data.get(CONF_URL)
            )
            else LISTS_SCAN_INTERVAL_WITHOUT_PUSH
        )

    @callback
    def async_push_closed(self) -> None:
        """Poll at the interval without push from now on, without reading."""
        previous = self.update_interval
        self._set_interval(self.data)
        # The scheduled poll still uses the interval with push; schedule it
        # again, as Home Assistant does only while entities listen. An
        # unchanged interval keeps its poll, so a flapping push can't delay it.
        if self.update_interval != previous and self._listeners:
            self._schedule_refresh()

    async def async_refresh_list(self, list_id: str) -> None:
        """Read the items of one list again after a change from Home Assistant."""
        async with self._fetch_lock:
            current = (self.data or {}).get(list_id)
            if current is None:
                return
            items, older_completed, confirmed = await self._read_items(list_id, current)
            if confirmed and items is not None:
                await self._reconcile_order(list_id, items)
            data = dict(self.data or {})
            data[list_id] = replace(
                current,
                items=items,
                older_completed=older_completed,
                confirmed=confirmed,
                read_at=dt_util.utcnow() if confirmed else current.read_at,
            )
            # Publish without async_set_updated_data, which would restart the
            # polling timer.
            self.data = data
        self.async_update_listeners()

    async def async_move_item(
        self, list_id: str, uid: str, previous_uid: str | None
    ) -> bool:
        """Move an active item atomically with respect to Alexa reads."""
        async with self._fetch_lock:
            alexa_list = (self.data or {}).get(list_id)
            if (
                alexa_list is None
                or alexa_list.items is None
                or not alexa_list.confirmed
            ):
                raise HomeAssistantError("Unable to reorder an unconfirmed Alexa list")
            return await self.order.async_move(
                list_id, _active_item_ids(alexa_list.items), uid, previous_uid
            )

    async def async_request_refresh(self) -> None:
        """Read the lists soon, after a push event or an update request.

        Requests within the cooldown share one read. A request that arrives
        while a read runs causes another read, because the running one may
        have captured the lists before the change. The debouncer of Home
        Assistant can drop such a request.
        """
        if self.unsupported:
            return
        self._read_requested = True
        if self._request_task is None or self._request_task.done():
            self._request_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_read_requested(),
                name=f"{DOMAIN} lists requested read",
            )

    async def _async_read_requested(self) -> None:
        """Run the requested reads; Home Assistant cancels this on unload."""
        while self._read_requested:
            await asyncio.sleep(LISTS_REFRESH_COOLDOWN)
            self._read_requested = False
            await self.async_refresh()

    async def async_discover(self) -> None:
        """Read the lists for the first time, retrying a failed read a few times.

        After the last retry, polling keeps trying.
        """
        await self.async_refresh()
        for delay in LISTS_DISCOVERY_RETRY_DELAYS:
            if self.data is not None:
                return
            await asyncio.sleep(delay)
            # A push or a poll may have read the lists in the meantime.
            if self.data is None:
                await self.async_refresh()


async def async_setup_entry(hass, config_entry, async_add_entities) -> bool:
    """Set up one to-do list entity per Alexa list of the account.

    The lists are read in a background task, so a slow or failing list API
    does not delay the setup of the account. The entities appear once the
    lists are read. Home Assistant cancels the task when the entry unloads.
    """
    account = get_account_for_entry_or_email(hass, config_entry)
    order = TodoOrder(hass, config_entry.entry_id)
    await order.async_load()
    coordinator = AlexaListsCoordinator(hass, config_entry, order)
    account[ACCOUNT_KEY] = coordinator

    async def _async_stop() -> None:
        if account.get(ACCOUNT_KEY) is coordinator:
            account.pop(ACCOUNT_KEY, None)
        await coordinator.async_shutdown()

    config_entry.async_on_unload(_async_stop)

    known: set[str] = set()

    @callback
    def _async_add_new_lists() -> None:
        new = [
            alexa_list
            for list_id, alexa_list in (coordinator.data or {}).items()
            if list_id not in known
        ]
        if not new:
            return
        known.update(alexa_list.list_id for alexa_list in new)
        async_add_entities(
            AlexaTodoList(coordinator, config_entry, alexa_list) for alexa_list in new
        )
        # The sensor platform keeps its add callback on the account, as the
        # media players use it; without it the lists get no read sensors.
        if (add_sensors := account.get("sensor_add_devices")) is not None:
            add_sensors(
                [
                    AlexaListReadSensor(coordinator, config_entry, alexa_list)
                    for alexa_list in new
                ]
            )

    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_new_lists))

    async def _async_discover() -> None:
        await coordinator.async_discover()
        if coordinator.unsupported:
            _LOGGER.debug(
                "%s: Alexa lists are not available for this account",
                hide_email(coordinator.email),
            )
            # No list API, so nothing to poll.
            await coordinator.async_shutdown()

    config_entry.async_create_background_task(
        hass, _async_discover(), name=f"{DOMAIN} lists discovery"
    )
    return True


class AlexaTodoList(CoordinatorEntity[AlexaListsCoordinator], TodoListEntity):
    """An Alexa shopping, to-do or custom list."""

    _attr_has_entity_name = True
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.MOVE_TODO_ITEM
    )

    def __init__(
        self, coordinator: AlexaListsCoordinator, config_entry, alexa_list: AlexaList
    ) -> None:
        """Bind the entity to one list on the virtual Alexa Account device."""
        super().__init__(coordinator)
        self._list_id = alexa_list.list_id
        self._attr_unique_id = _unique_id(config_entry, alexa_list.list_id)
        self._attr_device_info = dr.DeviceInfo(
            identifiers={account_device_identifier(config_entry)},
        )
        description = LIST_DESCRIPTIONS.get(alexa_list.list_type)
        # Built-in lists keep their translated names; custom lists show the
        # name from Alexa and follow a rename there.
        self._custom = description is None
        if description:
            self.entity_description = description
        else:
            self._attr_name = alexa_list.name or "List"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Take over a new name of a custom list from Alexa."""
        alexa_list = self._list
        if self._custom and alexa_list is not None and alexa_list.name:
            self._attr_name = alexa_list.name
        super()._handle_coordinator_update()

    @property
    def _list(self) -> AlexaList | None:
        return (self.coordinator.data or {}).get(self._list_id)

    @property
    def available(self) -> bool:
        """Return whether the list exists and its items are known.

        A failed read keeps the cached items, so availability follows the
        cache, not ``last_update_success``.
        """
        alexa_list = self._list
        return alexa_list is not None and alexa_list.items is not None

    @property
    def todo_items(self) -> list[TodoItem] | None:
        """Return the items of the list."""
        alexa_list = self._list
        if alexa_list is None or alexa_list.items is None:
            return None
        item_ids = list(alexa_list.items)
        if self.coordinator.order.customized(self._list_id):
            item_ids = self.coordinator.order.ordered(
                self._list_id, _active_item_ids(alexa_list.items)
            ) + [
                uid
                for uid, item in alexa_list.items.items()
                if item.get("itemStatus") == ITEM_COMPLETE
            ]
        return [
            TodoItem(
                uid=item_id,
                summary=item.get("itemName") or "",
                status=(
                    TodoItemStatus.COMPLETED
                    if item.get("itemStatus") == ITEM_COMPLETE
                    else TodoItemStatus.NEEDS_ACTION
                ),
            )
            for item_id in item_ids
            for item in (alexa_list.items[item_id],)
        ]

    async def async_move_todo_item(
        self, uid: str, previous_uid: str | None = None
    ) -> None:
        """Move an active item locally, without changing the Alexa list."""
        if await self.coordinator.async_move_item(self._list_id, uid, previous_uid):
            self.async_write_ha_state()

    def _item(self, uid: str | None) -> dict[str, Any]:
        """Return the cached record of an item, which holds its version."""
        alexa_list = self._list
        items = alexa_list.items if alexa_list else None
        if not items or uid not in items:
            raise HomeAssistantError(f"Item {uid} is not on the Alexa list")
        return items[uid]

    async def _call(self, action: str, request: Callable) -> Any:
        """Run one list request and turn its failures into Home Assistant errors."""
        login = self.coordinator.login
        rejected = list_request_token(login)
        try:
            result = await request(login)
        except AlexapyLoginError as err:
            await self.coordinator.async_report_login_error(login, rejected)
            raise HomeAssistantError(f"Unable to {action}: {err}") from err
        except (AlexapyError, ClientError, ValueError) as err:
            raise HomeAssistantError(f"Unable to {action}: {err}") from err
        if result is None or result is False:
            raise HomeAssistantError(f"Unable to {action}: Alexa rejected the request")
        return result

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add an item to the list."""
        try:
            result = await self._call(
                "add the item",
                lambda login: AlexaAPI.add_list_item(
                    login, self._list_id, item.summary
                ),
            )
            if result.get("failures") or not result.get("itemInfoList"):
                raise HomeAssistantError(
                    "Unable to add the item: Alexa rejected the request"
                )
        finally:
            await self.coordinator.async_refresh_list(self._list_id)

    def _changes(
        self, item: TodoItem
    ) -> tuple[dict[str, Any], str | None, bool | None]:
        """Return the cached record and the name and status that differ from it."""
        record = self._item(item.uid)
        name = (
            item.summary
            if item.summary and item.summary != record.get("itemName")
            else None
        )
        completed: bool | None = item.status == TodoItemStatus.COMPLETED
        if completed == (record.get("itemStatus") == ITEM_COMPLETE):
            completed = None
        return record, name, completed

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Rename an item or check it off, in one request."""
        record, name, completed = self._changes(item)
        if name is None and completed is None:
            alexa_list = self._list
            if alexa_list is None or alexa_list.confirmed:
                return
            # The cache may be older than Alexa. Home Assistant copies omitted
            # fields from it, so after the read write nothing: a copy could undo Alexa.
            await self.coordinator.async_refresh_list(self._list_id)
            alexa_list = self._list
            if alexa_list is None or not alexa_list.confirmed:
                raise HomeAssistantError(
                    "Unable to update the item: the Alexa list could not be read "
                    "to confirm its current state"
                )
            return
        try:
            version = _version(record, "update the item")
            await self._call(
                "update the item",
                lambda login: AlexaAPI.update_list_item(
                    login,
                    self._list_id,
                    item.uid,
                    version,
                    name=name,
                    completed=completed,
                ),
            )
        finally:
            await self.coordinator.async_refresh_list(self._list_id)

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete items; a failed item does not stop the others.

        Only the given items are deleted. Clearing the completed items of a
        list whose read stopped before its older completed items leaves those
        in Alexa; the readback shows the next of them, and a warning says so.
        """
        records = {uid: self._item(uid) for uid in uids}
        alexa_list = self._list
        shown = alexa_list.items if alexa_list and alexa_list.items else {}
        completed = {
            uid
            for uid, record in shown.items()
            if record.get("itemStatus") == ITEM_COMPLETE
        }
        older_completed_left = bool(
            alexa_list
            and alexa_list.older_completed
            and completed
            and completed.issubset(records)
        )
        failed: list[str] = []
        try:
            for uid, record in records.items():
                try:
                    version = _version(record, "delete the item")
                    await self._call(
                        "delete the item",
                        lambda login, uid=uid, version=version: (
                            AlexaAPI.delete_list_item(
                                login, self._list_id, uid, version
                            )
                        ),
                    )
                except HomeAssistantError as err:
                    _LOGGER.debug("Unable to delete item %s: %s", uid, err)
                    failed.append(uid)
        finally:
            await self.coordinator.async_refresh_list(self._list_id)
        if failed:
            raise HomeAssistantError(
                f"Unable to delete {len(failed)} of {len(uids)} items from the Alexa list"
            )
        if older_completed_left:
            _LOGGER.warning(
                "%s: Removed the %d completed items that the list showed. Alexa "
                "keeps older completed items, which Home Assistant does not "
                "read; the next of them show up now. Remove them the same way, "
                "or in the Alexa app",
                self.entity_id,
                len(completed),
            )


class AlexaListReadSensor(CoordinatorEntity[AlexaListsCoordinator], SensorEntity):
    """When the items of one Alexa list were last read completely.

    Kept separate and disabled by default because a failed read leaves the
    to-do entity with cached items.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: AlexaListsCoordinator, config_entry, alexa_list: AlexaList
    ) -> None:
        """Bind the sensor to one list on the virtual Alexa Account device."""
        super().__init__(coordinator)
        self._list_id = alexa_list.list_id
        self._attr_unique_id = (
            f"{_unique_id(config_entry, alexa_list.list_id)}_last_read"
        )
        self._attr_device_info = dr.DeviceInfo(
            identifiers={account_device_identifier(config_entry)},
        )
        description = LIST_DESCRIPTIONS.get(alexa_list.list_type)
        self._custom = description is None
        if self._custom:
            self._attr_translation_key = "last_read"
            self._list_name = alexa_list.name
            self._set_custom_list_placeholder()
        else:
            self._attr_translation_key = f"{description.translation_key}_last_read"

    def _set_custom_list_placeholder(self) -> None:
        """Set the custom list name in the name translation and clear its cache."""
        self._attr_translation_placeholders = {"list": self._list_name or "List"}
        self.__dict__.pop("name", None)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow a new name of a custom list from Alexa."""
        alexa_list = self._list
        if self._custom and alexa_list is not None and alexa_list.name:
            self._list_name = alexa_list.name
            self._set_custom_list_placeholder()
        super()._handle_coordinator_update()

    @property
    def _list(self) -> AlexaList | None:
        return (self.coordinator.data or {}).get(self._list_id)

    @property
    def available(self) -> bool:
        """Return whether the list exists.

        A failed read keeps the cached list, so availability follows the
        cache, not ``last_update_success``.
        """
        return self._list is not None

    @property
    def native_value(self) -> datetime | None:
        """Return when the items were last read completely.

        A failed read of the list, or of all lists, leaves it as it is. The
        readback after a write counts as a read.
        """
        alexa_list = self._list
        return alexa_list.read_at if alexa_list is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return what the last complete read found.

        Older completed items that the read left out are not counted.
        """
        alexa_list = self._list
        if alexa_list is None or alexa_list.read_at is None:
            return None
        return {
            ATTR_LAST_READ_ITEMS: len(alexa_list.items or {}),
            ATTR_OLDER_COMPLETED_UNREAD: alexa_list.older_completed,
        }
