from homeassistant.const import CONF_URL

"""
Alexa Devices Amazon Kids child select.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
import contextlib
from datetime import timedelta
import logging

from alexapy import AlexaAPI, AlexapyLoginError
from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    NoEntitySpecifiedError,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_call_later

from . import CONF_EMAIL, DATA_ALEXAMEDIA, DOMAIN as ALEXA_DOMAIN, hide_email
from .alexa_media import AlexaMedia
from .amazon_kids import KIDS_CAPABLE_FAMILIES, OPTION_NONE, async_get_state
from .const import LOCAL_SPEAKER
from .helpers import (
    _catch_login_errors,
    add_devices,
    config_entry_config,
    get_account,
    get_account_for_entry_or_email,
    mark_platform_ready,
    safe_get,
)

_LOGGER = logging.getLogger(__name__)

# Only the alarm sound select polls, one request per Echo
SCAN_INTERVAL = timedelta(minutes=30)
PARALLEL_UPDATES = 1
SOUNDS_RETRY_DELAY = timedelta(minutes=1)
SOUNDS_MAX_RETRIES = 5


async def async_setup_platform(hass, config, add_devices_callback, discovery_info=None):
    """Set up the Alexa select platform."""
    devices: list[SelectEntity] = []
    account = None
    if config:
        account = config.get(CONF_EMAIL)
    if account is None and discovery_info:
        account = safe_get(discovery_info, ["config", CONF_EMAIL])
    if account is None:
        raise ConfigEntryNotReady
    account_url = (config or {}).get(CONF_URL)
    if not account_url and discovery_info:
        account_url = safe_get(discovery_info, ["config", CONF_URL])
    account_dict = get_account(hass, account, account_url)
    account_dict["select_add_devices"] = add_devices_callback
    login_obj = account_dict["login_obj"]
    kids_state = async_get_state(hass, account_dict, login_obj)
    media_players = account_dict["entities"]["media_player"]

    # One child select per Amazon Kids capable Echo. Only devices that already
    # have a media_player entity are used, so the configured include/exclude
    # device filters are inherited and unique ids stay account scoped.
    for key, device in account_dict["devices"]["media_player"].items():
        if device.get("deviceFamily") not in KIDS_CAPABLE_FAMILIES:
            continue
        device_type = device.get("deviceType")
        client = media_players.get(key)
        if not device_type or client is None:
            continue
        kids_state.track(client.device_serial_number, device_type)
        devices.append(
            AmazonKidsChildSelect(kids_state, login_obj, client, device_type)
        )

    listed = {select.unique_id for select in account_dict["entities"]["select"]}
    sound_devices: list[SelectEntity] = []
    for key, device in account_dict["devices"]["media_player"].items():
        client = media_players.get(key)
        if client is None or "CUSTOM_ALARM_TONE" not in device.get("capabilities", []):
            continue
        sound_select = AlexaAlarmSoundSelect(client)
        if sound_select.unique_id not in listed:
            sound_devices.append(sound_select)
    if sound_devices:
        if not await add_devices(
            hide_email(account), sound_devices, add_devices_callback
        ):
            return False
        account_dict["entities"]["select"].extend(sound_devices)

    bluetooth_selects: list[SelectEntity] = []
    for key, device in account_dict["devices"]["media_player"].items():
        client = media_players.get(key)
        if client is None or "PAIR_BT_SOURCE" not in device.get("capabilities", []):
            continue
        bluetooth_select = BluetoothSourceSelect(client)
        if bluetooth_select.unique_id not in listed:
            bluetooth_selects.append(bluetooth_select)
    if bluetooth_selects:
        if not await add_devices(
            hide_email(account), bluetooth_selects, add_devices_callback
        ):
            return False
        account_dict["entities"]["select"].extend(bluetooth_selects)

    if not devices:
        mark_platform_ready(account_dict, "select")
        return True

    async def _add_kids_selects() -> bool:
        selects = account_dict["entities"]["select"]
        # A platform refresh recreates only the selects that are not listed yet.
        listed = {select.unique_id for select in selects}
        current_clients = account_dict["entities"]["media_player"]
        current_devices = account_dict["devices"]["media_player"]
        missing = []
        for entity in devices:
            if entity.unique_id in listed:
                continue
            serial = getattr(entity, "_serial", None)
            client = getattr(entity, "_client", None)
            if serial is not None and (
                serial not in current_devices
                or current_clients.get(serial) is not client
            ):
                continue
            missing.append(entity)
        if not missing:
            return True
        added = await add_devices(hide_email(account), missing, add_devices_callback)
        if added:
            selects.extend(missing)
        return added

    result = await kids_state.async_add_when_dashboard(_add_kids_selects)
    await kids_state.async_start()
    if result:
        mark_platform_ready(account_dict, "select")
    return result


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Set up the Alexa select platform by config_entry."""
    return await async_setup_platform(
        hass, config_entry_config(config_entry), async_add_devices, discovery_info=None
    )


async def async_unload_entry(hass, entry) -> bool:
    """Unload a config entry."""
    account_dict = get_account_for_entry_or_email(hass, entry)
    _LOGGER.debug("Attempting to unload selects")
    for select in account_dict["entities"].get("select", []):
        await select.async_remove()
    return True


class AmazonKidsChildSelect(SelectEntity):
    """The child profile an Echo is assigned to for Amazon Kids.

    Selecting a child turns Amazon Kids on for that device and assigns it to
    that child; selecting "None" releases the device again.
    """

    _attr_has_entity_name = True
    _attr_name = "Amazon Kids child"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:account-child-outline"
    _attr_should_poll = False

    def __init__(self, kids_state, login, client, device_type: str) -> None:
        """Initialize the Amazon Kids child select."""
        self._kids = kids_state
        self._login = login
        self._client = client
        self._serial = client.device_serial_number
        self._device_type = device_type

    @property
    def unique_id(self):
        """Return the unique id, scoped to the account like the media player."""
        return f"{self._client.unique_id}_amazon_kids_profile"

    @property
    def options(self) -> list[str]:
        """Return the household's child profiles plus "None"."""
        return [*self._kids.child_options, OPTION_NONE]

    @property
    def current_option(self):
        """Return the assigned child, or "None" while child mode is off.

        Reads as unknown while child mode is on but the child is not known,
        and for a child missing from the profile list, so the state is never
        reported as released by mistake nor falls outside ``options``.
        """
        state = self._kids.state(self._serial)
        if state["kids"] is None:
            return None
        if not state["kids"]:
            return OPTION_NONE
        return self._kids.child_option(state["child"])

    @property
    def available(self):
        """Return whether the state is known."""
        return self._kids.state(self._serial)["kids"] is not None

    @property
    def device_info(self):
        """Attach to the Echo device."""
        return {
            "identifiers": {(DATA_ALEXAMEDIA, self._client.unique_id)},
        }

    async def async_added_to_hass(self):
        """Subscribe to shared Amazon Kids state updates."""
        self.async_on_remove(self._kids.async_add_listener(self.async_write_ha_state))

    @_catch_login_errors
    async def async_select_option(self, option: str) -> None:
        """Assign the Echo to a child profile, or release it."""
        if option == OPTION_NONE:
            await AlexaAPI.disable_child_mode(
                self._login, self._serial, self._device_type
            )
        else:
            child_id = self._kids.child_id(option)
            if not child_id:
                raise HomeAssistantError(f"Unknown Amazon Kids child profile: {option}")
            await AlexaAPI.enable_child_mode(
                self._login, self._serial, self._device_type, child_id
            )
        await self._kids.async_refresh()


class AlexaAlarmSoundSelect(SelectEntity, AlexaMedia):
    """The sound an Echo uses for new alarms."""

    _attr_has_entity_name = True
    _attr_translation_key = "alarm_sound"
    _attr_icon = "mdi:alarm-note"
    _attr_entity_category = EntityCategory.CONFIG
    _unrecorded_attributes = frozenset({"sound_ids"})

    def __init__(self, client) -> None:
        """Initialize the Alexa select."""
        self._client = client
        self._sounds: dict[str, str] = {}
        self._sound_id: str | None = None
        self._sounds_retries = 0
        self._sounds_retry_unsub = None
        self._sounds_retry_task = None
        # Home Assistant keeps self.hass after removal, so track it here.
        self._removed = False
        self._attr_unique_id = f"{client.unique_id}_alarm_sound"
        self._attr_device_info = {"identifiers": {(ALEXA_DOMAIN, client.unique_id)}}
        super().__init__(client, client._login)

    @property
    def _device(self) -> dict:
        return get_account(
            self.hass, self.email, getattr(getattr(self, "_login", None), "url", None)
        )["devices"]["media_player"].get(self._client.device_serial_number, {})

    @property
    def options(self) -> list[str]:
        """Return the names of the sounds."""
        return list(dict.fromkeys(self._sounds.values()))

    @property
    def extra_state_attributes(self) -> dict:
        """Return the sound ids that the alarm services take."""
        return {"sound_ids": dict(self._sounds)}

    @property
    def current_option(self) -> str | None:
        """Return the name of the default alarm sound."""
        return self._sounds.get(self._sound_id)

    @property
    def available(self):
        """Return the availability of the select."""
        return self._client.available and bool(self._sounds)

    async def async_added_to_hass(self):
        """Read the sounds once the entity is added."""
        self._removed = False
        self.async_schedule_update_ha_state(True)

    async def async_will_remove_from_hass(self):
        """Cancel a pending sound-list retry and any retry already running."""
        self._removed = True
        self._cancel_sounds_retry()
        task = self._sounds_retry_task
        self._sounds_retry_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _cancel_sounds_retry(self) -> None:
        if self._sounds_retry_unsub:
            self._sounds_retry_unsub()
            self._sounds_retry_unsub = None

    @callback
    def _async_retry_sounds(self, _now) -> None:
        self._sounds_retry_unsub = None
        if self._sounds_retry_task is not None:
            self._sounds_retry_task.cancel()
        self._sounds_retry_task = self.hass.async_create_task(
            self._async_tracked_sounds_retry(), f"{self.entity_id} alarm sound list"
        )

    async def _async_tracked_sounds_retry(self) -> None:
        """Stay cancellable until the login error handler has finished too."""
        try:
            await self._async_retry_sound_list()
        finally:
            if self._sounds_retry_task is asyncio.current_task():
                self._sounds_retry_task = None

    @_catch_login_errors
    async def _async_retry_sound_list(self) -> None:
        """Read only the sound list; the default sound keeps the normal poll."""
        if self._removed:
            return
        try:
            await self._async_read_sound_list()
        except AlexapyLoginError:
            # Re-raised so _catch_login_errors can attempt the relogin;
            # the broad handler below would swallow it as a read failure.
            raise
        except Exception as ex:  # pylint: disable=broad-except
            # Logged rather than raised: nothing awaits this task, and the
            # next retry or the normal poll reads the list again.
            _LOGGER.debug(
                "%s: alarm sound list read failed: %s",
                hide_email(self.email),
                ex,
            )
        finally:
            self._schedule_sounds_retry()
        if self._sounds and not self._removed:
            self.async_write_ha_state()

    async def _async_read_sound_list(self) -> None:
        device = self._device
        sounds = await AlexaAPI.get_notification_sounds(
            self._login,
            self._client.device_serial_number,
            device["deviceType"],
            device.get("softwareVersion", ""),
        )
        for sound in sounds or []:
            name = sound.get("displayName")
            if sound.get("id") and name:
                self._sounds[sound["id"]] = name

    def _schedule_sounds_retry(self) -> None:
        """Retry an empty sound list soon instead of at the next poll."""
        if self._sounds:
            self._sounds_retries = 0
            self._cancel_sounds_retry()
            return
        if (
            self.hass is None
            or self._removed
            or self._sounds_retry_unsub
            or self._sounds_retries >= SOUNDS_MAX_RETRIES
        ):
            return
        self._sounds_retries += 1
        self._sounds_retry_unsub = async_call_later(
            self.hass, SOUNDS_RETRY_DELAY, self._async_retry_sounds
        )

    @_catch_login_errors
    async def async_update(self) -> None:
        """Read the default alarm sound, and the sound list until it is read."""
        device = self._device
        try:
            if not self._sounds:
                await self._async_read_sound_list()
            sound = await AlexaAPI.get_default_notification_sound(
                self._login, self._client.device_serial_number, device["deviceType"]
            )
            if sound:
                self._sound_id = sound.get("id")
        finally:
            self._schedule_sounds_retry()

    @_catch_login_errors
    async def async_select_option(self, option: str) -> None:
        """Set the default alarm sound."""
        sound_id = next(key for key, name in self._sounds.items() if name == option)
        if not await AlexaAPI.set_default_notification_sound(
            self._login,
            self._client.device_serial_number,
            self._device["deviceType"],
            sound_id,
        ):
            raise HomeAssistantError(
                f"Could not set the alarm sound of {self._client.device_name}"
            )
        self._sound_id = sound_id
        self.async_write_ha_state()


class BluetoothSourceSelect(SelectEntity, AlexaMedia):
    """Choose which paired Bluetooth device the Echo is connected to."""

    _attr_has_entity_name = True
    _attr_translation_key = "bluetooth_source"
    _attr_icon = "mdi:bluetooth-connect"
    _attr_should_poll = False

    def __init__(self, client) -> None:
        """Initialize the Bluetooth source select."""
        self._client = client
        self._attr_unique_id = f"{client.unique_id}_bluetooth_source"
        self._attr_device_info = {
            "identifiers": {(ALEXA_DOMAIN, client.unique_id)},
        }
        super().__init__(client, client._login)

    @property
    def options(self) -> list[str]:
        """Return the paired Bluetooth audio sources."""
        return [s for s in self._client.source_list if s != LOCAL_SPEAKER]

    @property
    def current_option(self) -> str | None:
        """Return the connected source, if it is still paired."""
        source = self._client._get_source()
        return source if source in self.options else None

    @property
    def available(self) -> bool:
        """Only offer the list while a Bluetooth source is connected."""
        return bool(
            self._client.available and self._client._has_connected_bluetooth_source
        )

    @property
    def assumed_state(self) -> bool:
        """Return whether the state is assumed."""
        return self._client.assumed_state

    @property
    def extra_state_attributes(self) -> dict:
        """Return the connected and paired devices."""
        return {
            "connected_device": self.current_option,
            "paired_devices": self.options,
        }

    async def async_added_to_hass(self) -> None:
        """Follow the media player's source and availability."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{ALEXA_DOMAIN}_{hide_email(self.email)}"[0:32],
                self._handle_event,
            )
        )

    @callback
    def _handle_event(self, event) -> None:
        """Refresh the select after a media or availability event."""
        change = event.get("bluetooth_change")
        if isinstance(change, dict) and change.get("deviceSerialNumber") not in (
            None,
            self._client.device_serial_number,
        ):
            return
        if not any(
            key in event
            for key in ("bluetooth_change", "player_state", "availability_update")
        ):
            return
        try:
            self.schedule_update_ha_state()
        except NoEntitySpecifiedError:
            pass

    @_catch_login_errors
    async def async_select_option(self, option: str) -> None:
        """Connect the Echo to the chosen Bluetooth source."""
        await self._client.async_select_source(option)
        self.async_write_ha_state()
