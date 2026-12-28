"""Persist only the last observed Alexa volume for each account/device."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import logging
from string import hexdigits
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
STORAGE_VERSION = 1
SAVE_DELAY = 10


def valid_level(value: Any) -> bool:
    """Return whether a value is a finite, normalized volume (not a bool)."""
    return type(value) in (int, float) and 0 <= value <= 1


def _key(owner: str, serial: str) -> str:
    """Use immutable device identity, not a mutable entity ID or display name."""
    return sha256(f"{owner}\0{serial}".encode()).hexdigest()


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(
        hass,
        STORAGE_VERSION,
        f"{DOMAIN}.volume_cache.{entry_id}",
        private=True,
        atomic_writes=True,
    )


class VolumeCache:
    """One volume-only store per config entry, shared across its Echoes."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._levels: dict[str, float] = {}
        self._load_lock = asyncio.Lock()
        self._loaded = False
        self._valid = True
        self._changed = False
        self._closed = False

    async def async_load(self) -> None:
        """Load once, without replacing unreadable or incompatible data."""
        async with self._load_lock:
            if self._loaded or self._closed:
                return
            try:
                data = await self._store.async_load()
            except (
                HomeAssistantError,
                OSError,
                KeyError,
                TypeError,
                ValueError,
                NotImplementedError,
            ):
                self._valid = False
                _LOGGER.warning("Unable to load local Alexa volume cache")
            else:
                if data is not None:
                    if not isinstance(data, dict) or not isinstance(
                        data.get("levels"), dict
                    ):
                        self._valid = False
                        _LOGGER.warning("Invalid local Alexa volume cache")
                    else:
                        self._levels = {
                            key: float(value)
                            for key, value in data["levels"].items()
                            if (
                                isinstance(key, str)
                                and len(key) == 64
                                and all(character in hexdigits for character in key)
                                and valid_level(value)
                            )
                        }
            self._loaded = True

    def level(self, owner: str, serial: str) -> float | None:
        """Return a saved observation, never a default value."""
        return self._levels.get(_key(owner, serial))

    @callback
    def async_record(self, owner: str, serial: str, level: Any) -> None:
        """Save only changed, genuine observations, using HA's delayed writer."""
        if (
            self._closed
            or not self._loaded
            or not self._valid
            or not valid_level(level)
        ):
            return
        key = _key(owner, serial)
        if self._levels.get(key) == level:
            return
        self._levels[key] = float(level)
        self._changed = True
        # Snapshot on the event loop; the storage callback can run in an executor.
        data = {"levels": dict(self._levels)}
        self._store.async_delay_save(lambda: data, SAVE_DELAY)

    async def async_close(self) -> None:
        """Flush on unload so a new instance cannot race an old pending save."""
        async with self._load_lock:
            if self._closed:
                return
            self._closed = True
            if self._changed:
                try:
                    await self._store.async_save({"levels": dict(self._levels)})
                except OSError:
                    _LOGGER.warning("Unable to save local Alexa volume cache")

    async def async_remove(self) -> None:
        """Stop writes and remove this entry's cache."""
        await self.async_close()
        await self._store.async_remove()


async def async_remove_volume_cache(hass: HomeAssistant, entry) -> None:
    """Remove this cache even when setup did not finish."""
    account = getattr(entry, "runtime_data", None)
    cache = account.get("volume_cache") if account is not None else None
    if isinstance(cache, VolumeCache):
        await cache.async_remove()
    else:
        await _store(hass, entry.entry_id).async_remove()
