"""Runtime data for the Alexa Media Player integration.

The integration keeps every per-entry value in :class:`AlexaRuntimeData`, which
Home Assistant exposes as ``ConfigEntry.runtime_data``. Nothing in this module
reads or writes ``hass.data``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_URL

from .const import (
    DEFAULT_EXTENDED_ENTITY_DISCOVERY,
    DEFAULT_PUBLIC_URL,
    DEFAULT_QUEUE_DELAY,
)

if TYPE_CHECKING:
    from alexapy import AlexaLogin, HTTP2EchoClient

    from .coordinator import AlexaMediaCoordinator

_LOGGER = logging.getLogger(__name__)

_MISSING = object()


@dataclass
class AlexaRuntimeData:
    """Runtime state owned by one config entry.

    The typed fields cover the values shared by several platforms. Values that
    only one platform uses are still accepted through the mapping helpers
    (``data["key"]``, ``data.get``, ``data.setdefault`` and friends) so a
    platform can keep its own bookkeeping without a shared dictionary.
    """

    # Core components (optional to support partial initialisation)
    login_obj: AlexaLogin | None = None
    config_entry: ConfigEntry | None = None
    coordinator: AlexaMediaCoordinator | None = None
    setup_alexa: Callable | None = None

    # HTTP2 Push connection
    http2: HTTP2EchoClient | None = None
    http2error: int = 0
    http2_lastattempt: float = 0.0
    http2_commands: dict[str, float] = field(default_factory=dict)
    http2_activity: dict[str, Any] = field(
        default_factory=lambda: {"serials": {}, "refreshed": {}}
    )

    # Device storage
    devices: dict[str, Any] = field(
        default_factory=lambda: {
            "media_player": {},
            "switch": {},
            "number": {},
            "guard": [],
            "light": [],
            "binary_sensor": [],
            "temperature": [],
            "smart_switch": [],
        }
    )
    entities: dict[str, Any] = field(
        default_factory=lambda: {
            "media_player": {},
            "switch": {},
            "number": {},
            "amazon_kids_switch": [],
            "select": [],
            "sensor": {},
            "light": [],
            "binary_sensor": [],
            "alarm_control_panel": {},
            "smart_switch": [],
            "button": {},
        }
    )
    excluded: dict[str, Any] = field(default_factory=dict)

    # State tracking
    new_devices: bool = True
    auth_info: dict[str, Any] | None = None
    should_get_network: bool = True
    second_account_index: int = 0
    first_run: bool = True
    display_states: dict[str, Any] = field(default_factory=dict)

    # Notifications
    notifications: dict[str, Any] = field(default_factory=dict)
    notifications_pending: set[str] = field(default_factory=set)
    notifications_requested: asyncio.Event = field(default_factory=asyncio.Event)
    notifications_refresh_task: asyncio.Task | None = None
    notifications_retry_count: int = 0
    last_notif_poll: float = 0.0
    notifications_read_started: float = 0.0
    reported_dismissals: set[tuple[str, str, int]] = field(default_factory=set)
    # When an edited alarm was turned off again, by serial and index.
    alarms_restored: dict[tuple[str, str], float] = field(default_factory=dict)

    # Last called tracking
    last_called: dict[str, Any] | None = None
    last_called_customer_history_ts: int = 0
    last_called_probe_task: asyncio.Task | None = None
    last_called_probe_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_called_probe_last_run: float = 0.0
    last_push_activity: float = 0.0

    # Options (mirrored from config_entry)
    options: dict[str, Any] = field(default_factory=dict)

    # Listeners for cleanup
    listeners: list[Callable] = field(default_factory=list)

    # Platform-owned bookkeeping that has no dedicated typed field yet.
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        """Initialize computed fields after dataclass creation."""
        # Keys removed through the mapping facade stay absent until set again.
        self._removed: set[str] = set()
        # Initialize options from config_entry if available
        if self.config_entry:
            from .const import (
                CONF_DEBUG,
                CONF_EXCLUDE_DEVICES,
                CONF_EXTENDED_ENTITY_DISCOVERY,
                CONF_INCLUDE_DEVICES,
                CONF_LEGACY_TTS_WWW,
                CONF_PUBLIC_URL,
                CONF_QUEUE_DELAY,
                CONF_SCAN_INTERVAL,
                DEFAULT_LEGACY_TTS_WWW,
                DEFAULT_SCAN_INTERVAL,
            )
            from .helpers import config_entry_option

            self.options = {
                CONF_INCLUDE_DEVICES: config_entry_option(
                    self.config_entry, CONF_INCLUDE_DEVICES, ""
                ),
                CONF_EXCLUDE_DEVICES: config_entry_option(
                    self.config_entry, CONF_EXCLUDE_DEVICES, ""
                ),
                CONF_QUEUE_DELAY: config_entry_option(
                    self.config_entry, CONF_QUEUE_DELAY, DEFAULT_QUEUE_DELAY
                ),
                CONF_SCAN_INTERVAL: config_entry_option(
                    self.config_entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                ),
                CONF_PUBLIC_URL: config_entry_option(
                    self.config_entry, CONF_PUBLIC_URL, DEFAULT_PUBLIC_URL
                ),
                CONF_LEGACY_TTS_WWW: config_entry_option(
                    self.config_entry, CONF_LEGACY_TTS_WWW, DEFAULT_LEGACY_TTS_WWW
                ),
                CONF_EXTENDED_ENTITY_DISCOVERY: config_entry_option(
                    self.config_entry,
                    CONF_EXTENDED_ENTITY_DISCOVERY,
                    DEFAULT_EXTENDED_ENTITY_DISCOVERY,
                ),
                CONF_DEBUG: config_entry_option(self.config_entry, CONF_DEBUG, False),
            }

    @property
    def email(self) -> str:
        """Return the stored account email.

        The config entry is authoritative: a reauth can temporarily change the
        shared login email before it succeeds, and lookups must keep using the
        stored email until the entry itself is updated.
        """
        if self.config_entry is not None:
            email = self.config_entry.data.get(CONF_EMAIL)
            if isinstance(email, str) and email:
                return email
        login = self.get("login_obj")
        if login is not None:
            return login.email or ""
        return ""

    @property
    def url(self) -> str:
        """Return the account URL, even before the login object exists."""
        login = self.get("login_obj")
        if login is not None:
            return login.url or ""
        if self.config_entry is not None:
            return self.config_entry.data.get(CONF_URL, "")
        return ""

    # ------------------------------------------------------------------
    # Legacy mapping access
    # ------------------------------------------------------------------
    def _known_field(self, key: str) -> Any:
        """Return a typed field value or ``_MISSING``."""
        if key in self.__dataclass_fields__ and key != "extra":
            return getattr(self, key)
        return _MISSING

    def __setattr__(self, name: str, value: Any) -> None:
        """Keep the mapping view in sync with a direct field assignment."""
        object.__setattr__(self, name, value)
        extra = self.__dict__.get("extra")
        if extra is not None and name in extra:
            extra[name] = value
        removed = self.__dict__.get("_removed")
        if removed is not None:
            removed.discard(name)

    def _drop_field(self, key: str) -> None:
        """Clear a typed field and remember that it was removed."""
        object.__setattr__(self, key, None)
        self.extra.pop(key, None)
        self._removed.add(key)

    def __getitem__(self, key: str) -> Any:
        """Return a runtime value by its legacy dictionary key."""
        if key in self.extra:
            return self.extra[key]
        if key in self._removed:
            raise KeyError(key)
        value = self._known_field(key)
        if value is not _MISSING:
            return value
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        """Store a runtime value under its legacy dictionary key."""
        if key in self.__dataclass_fields__ and key != "extra":
            # Typed keys live on the dataclass; extra is only for untyped ones.
            setattr(self, key, value)
        else:
            self.extra[key] = value

    def __delitem__(self, key: str) -> None:
        """Delete a runtime value by its legacy dictionary key."""
        is_field = key in self.__dataclass_fields__ and key != "extra"
        if key in self.extra:
            del self.extra[key]
        elif not is_field or key in self._removed:
            raise KeyError(key)
        if is_field:
            self._drop_field(key)

    def __contains__(self, key: object) -> bool:
        """Return whether a legacy key is present."""
        if not isinstance(key, str) or key in self._removed:
            return False
        if key in self.extra:
            return True
        return key in self.__dataclass_fields__ and key != "extra"

    def get(self, key: str, default: Any = None) -> Any:
        """Return a runtime value by key, or ``default`` when absent."""
        try:
            return self[key]
        except KeyError:
            return default

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        """Remove and return a legacy key."""
        is_field = key in self.__dataclass_fields__ and key != "extra"
        if key in self._removed:
            if default is _MISSING:
                raise KeyError(key)
            return default
        if key in self.extra:
            value = self.extra[key]
        elif is_field:
            value = getattr(self, key)
        elif default is _MISSING:
            raise KeyError(key)
        else:
            return default
        if is_field:
            self._drop_field(key)
        else:
            del self.extra[key]
        return value

    def setdefault(self, key: str, default: Any = None) -> Any:
        """Return a legacy key, creating it with ``default`` when absent."""
        try:
            return self[key]
        except KeyError:
            self[key] = default
            return default

    def update(self, values: dict[str, Any]) -> None:
        """Apply several legacy keys at once."""
        for key, value in values.items():
            self[key] = value

    def keys(self):
        """Return the legacy keys once each, so ``dict(account)`` works."""
        keys = [
            key
            for key in self.__dataclass_fields__
            if key != "extra" and key not in self._removed
        ]
        for key in self.extra:
            if key not in keys and key not in self._removed:
                keys.append(key)
        return keys

    def items(self):
        """Return legacy key/value pairs."""
        for key in self.keys():
            yield key, self[key]

    def values(self):
        """Return legacy values."""
        for key in self.keys():
            yield self[key]

    def __iter__(self):
        """Iterate over legacy keys."""
        return iter(self.keys())

    # ------------------------------------------------------------------
    # Entity helpers
    # ------------------------------------------------------------------
    def get_device(self, device_type: str, serial: str) -> Any | None:
        """Get a device by type and serial."""
        devices = self.devices.get(device_type, {})
        if isinstance(devices, dict):
            return devices.get(serial)
        if isinstance(devices, list):
            for device in devices:
                if isinstance(device, dict) and device.get("serialNumber") == serial:
                    return device
                if (
                    device
                    and hasattr(device, "serialNumber")
                    and device.serialNumber == serial
                ):
                    return device
        return None

    def get_entity(self, entity_type: str, key: str) -> Any | None:
        """Get an entity by type and key."""
        entities = self.entities.get(entity_type, {})
        if isinstance(entities, dict):
            return entities.get(key)
        if isinstance(entities, list):
            for entity in entities:
                if hasattr(entity, "unique_id") and entity.unique_id == key:
                    return entity
                if hasattr(entity, "serial") and entity.serial == key:
                    return entity
        return None

    def add_listener(self, unsub: Callable) -> None:
        """Add a listener for cleanup."""
        self.listeners.append(unsub)
