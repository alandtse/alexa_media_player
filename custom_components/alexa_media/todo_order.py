"""Persist Home Assistant's local order of Alexa list items."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from .const import DOMAIN

STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__)


class _OrderStore(Store):
    """A store that remembers a failed write.

    ``Store.async_save`` logs a write error and returns, so without this a move
    that was never written would be reported as saved.
    """

    write_error: Exception | None = None

    async def _async_write_data(self, *args: Any) -> None:
        """Write the data, keeping the error Home Assistant only logs."""
        try:
            await super()._async_write_data(*args)
        except (SerializationError, WriteError) as err:
            self.write_error = err
            raise


def _store(hass: HomeAssistant, entry_id: str) -> _OrderStore:
    """Create the entry-specific store without including account credentials."""
    return _OrderStore(
        hass,
        STORAGE_VERSION,
        f"{DOMAIN}.todo_order.{entry_id}",
        private=True,
        atomic_writes=True,
    )


async def async_remove_order(hass: HomeAssistant, entry_id: str) -> None:
    """Remove an entry's order, even when its platform was never loaded."""
    await _store(hass, entry_id).async_remove()


class TodoOrder:
    """Store only customized orders, keyed by list and active item IDs."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create an order store for one account."""
        self._store = _store(hass, entry_id)
        self._orders: dict[str, list[str]] = {}
        self._lock = asyncio.Lock()
        self._valid = True

    async def async_load(self) -> None:
        """Load the ordering, without overwriting an unexpected storage format."""
        try:
            data: Any = await self._store.async_load()
        except (HomeAssistantError, OSError) as err:
            self._valid = False
            _LOGGER.warning("Unable to load the local Alexa list order: %s", err)
            return
        if data is None:
            return
        if not isinstance(data, dict) or not isinstance(data.get("lists"), dict):
            self._valid = False
            _LOGGER.warning("Unable to load the local Alexa list order: invalid data")
            return
        orders = data["lists"]
        if not all(
            isinstance(key, str)
            and isinstance(value, list)
            and all(isinstance(uid, str) and uid for uid in value)
            and len(value) == len(set(value))
            for key, value in orders.items()
        ):
            self._valid = False
            _LOGGER.warning("Unable to load the local Alexa list order: invalid data")
            return
        self._orders = {key: list(value) for key, value in orders.items()}

    def ordered(self, list_id: str, active: list[str]) -> list[str]:
        """Return active IDs in local order, appending previously unseen IDs."""
        if list_id not in self._orders:
            return active
        available = set(active)
        result = [uid for uid in self._orders[list_id] if uid in available]
        known = set(result)
        return result + [uid for uid in active if uid not in known]

    def customized(self, list_id: str) -> bool:
        """Return whether a list has a locally customized order."""
        return list_id in self._orders

    async def _save(self, orders: dict[str, list[str]]) -> None:
        """Save a snapshot before replacing the in-memory order."""
        if not self._valid:
            raise HomeAssistantError(
                "Unable to save the Alexa list order: stored data could not be loaded"
            )
        self._store.write_error = None
        try:
            await self._store.async_save({"lists": orders})
        except OSError as err:
            raise HomeAssistantError("Unable to save the Alexa list order") from err
        if self._store.write_error is not None:
            raise HomeAssistantError(
                "Unable to save the Alexa list order"
            ) from self._store.write_error
        self._orders = orders

    async def async_reconcile(self, list_id: str, active: list[str]) -> None:
        """Update a customized order after a confirmed read of the active items."""
        async with self._lock:
            if list_id not in self._orders:
                return
            result = self.ordered(list_id, active)
            if result != self._orders[list_id]:
                await self._save({**self._orders, list_id: result})

    async def async_move(
        self, list_id: str, active: list[str], uid: str, previous_uid: str | None
    ) -> bool:
        """Move an active item, returning whether its position changed."""
        async with self._lock:
            result = self.ordered(list_id, active)
            if uid not in result:
                raise HomeAssistantError("The item is not an active Alexa list item")
            if previous_uid is not None and previous_uid not in result:
                raise HomeAssistantError(
                    "The preceding item is not an active Alexa list item"
                )
            if uid == previous_uid:
                return False
            updated = list(result)
            updated.remove(uid)
            index = updated.index(previous_uid) + 1 if previous_uid is not None else 0
            updated.insert(index, uid)
            if updated == result:
                return False
            await self._save({**self._orders, list_id: updated})
            return True
