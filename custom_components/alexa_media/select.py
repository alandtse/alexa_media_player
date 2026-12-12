from homeassistant.const import CONF_URL

"""
Alexa Devices Amazon Kids child select.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

from datetime import timedelta
import logging

from alexapy import AlexaAPI
from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    NoEntitySpecifiedError,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from . import CONF_EMAIL, DATA_ALEXAMEDIA, DOMAIN as ALEXA_DOMAIN, hide_email
from .alexa_media import AlexaMedia
from .amazon_kids import KIDS_CAPABLE_FAMILIES, OPTION_NONE, async_get_state
from .bluetooth import (
    bluetooth_connected_name,
    bluetooth_current_address,
    bluetooth_current_source,
    bluetooth_event_applies,
    bluetooth_is_on,
    bluetooth_option_devices,
    bluetooth_option_for_source,
)
from .helpers import (
    _catch_login_errors,
    add_devices,
    config_entry_config,
    get_account,
    get_account_for_entry_or_email,
    safe_get,
)

_LOGGER = logging.getLogger(__name__)

# Only the alarm sound select polls, one request per Echo
SCAN_INTERVAL = timedelta(minutes=30)
PARALLEL_UPDATES = 1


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
        return True

    async def _add_kids_selects() -> bool:
        selects = account_dict["entities"]["select"]
        # A failed add is retried, so only list the selects once.
        selects.extend([s for s in devices if s not in selects])
        return await add_devices(hide_email(account), devices, add_devices_callback)

    result = await kids_state.async_add_when_dashboard(_add_kids_selects)
    await kids_state.async_start()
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

    def __init__(self, client) -> None:
        """Initialize the Alexa select."""
        self._client = client
        self._sounds: dict[str, str] = {}
        self._sound_id: str | None = None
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
    def current_option(self) -> str | None:
        """Return the name of the default alarm sound."""
        return self._sounds.get(self._sound_id)

    @property
    def available(self):
        """Return the availability of the select."""
        return self._client.available and bool(self._sounds)

    async def async_added_to_hass(self):
        """Read the sounds once the entity is added."""
        self.async_schedule_update_ha_state(True)

    @_catch_login_errors
    async def async_update(self) -> None:
        """Read the default alarm sound, and the sound list the first time."""
        device = self._device
        if not self._sounds:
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
        sound = await AlexaAPI.get_default_notification_sound(
            self._login, self._client.device_serial_number, device["deviceType"]
        )
        if sound:
            self._sound_id = sound.get("id")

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
        return list(bluetooth_option_devices(self._client))

    @property
    def current_option(self) -> str | None:
        """Return the source the player is using, if any."""
        return bluetooth_option_for_source(
            self._client,
            bluetooth_current_source(self._client),
            bluetooth_current_address(self._client),
        )

    @property
    def available(self) -> bool:
        """Only offer the list while Bluetooth is actually on."""
        return bool(self._client.available and bluetooth_is_on(self._client))

    @property
    def assumed_state(self) -> bool:
        """Return whether the state is assumed."""
        return self._client.assumed_state

    @property
    def extra_state_attributes(self) -> dict:
        """Return the connected and paired devices."""
        return {
            "connected_device": bluetooth_connected_name(self._client),
            "paired_devices": list(bluetooth_option_devices(self._client)),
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
        """Refresh the select after a relevant account event."""
        if not bluetooth_event_applies(
            event,
            self._client.device_serial_number,
            getattr(self._client._login, "url", None),
        ):
            return
        try:
            self.schedule_update_ha_state()
        except NoEntitySpecifiedError:
            pass

    @_catch_login_errors
    async def async_select_option(self, option: str) -> None:
        """Connect the Echo to the chosen Bluetooth source."""
        device = bluetooth_option_devices(self._client).get(option)
        if device is None:
            raise HomeAssistantError(f"Unknown Bluetooth source: {option}")
        if not await self._client.async_connect_bluetooth(
            device["address"], str(device["friendlyName"])
        ):
            raise HomeAssistantError("Alexa did not confirm the Bluetooth connection")
        self.async_write_ha_state()
