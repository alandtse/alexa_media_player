from homeassistant.const import CONF_PASSWORD, CONF_URL

"""
Alexa Devices Switches.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
import datetime
from functools import partial
import logging

from alexapy import AlexaAPI
from homeassistant.core import callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    NoEntitySpecifiedError,
    PlatformNotReady,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import (
    CONF_EMAIL,
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_DEVICES,
    DOMAIN as ALEXA_DOMAIN,
    account_device_identifier,
    hide_email,
    hide_serial,
)
from .alexa_entity import (
    control_refused,
    parse_availability_from_coordinator,
    parse_power_from_coordinator,
    parse_value_from_coordinator,
)
from .alexa_media import AlexaMedia
from .amazon_kids import KIDS_CAPABLE_FAMILIES, async_get_state
from .aqm_led import resolve_endpoint_id, set_led_state
from .const import (
    ATTR_ALARM_ID,
    ATTR_ENTITY_ID,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONNECTED_DEVICES_RELOAD_FAILED,
    DEFAULT_EXTENDED_ENTITY_DISCOVERY,
    LOCAL_SPEAKER,
    SERVICE_DISABLE_ALARM,
    SERVICE_ENABLE_ALARM,
)
from .display import (
    DISPLAY_REGISTRATION_ATTEMPTS,
    DISPLAY_REGISTRATION_RETRY_DELAY,
    SETTING_ADAPTIVE_BRIGHTNESS,
    SETTING_DISPLAY_POWER,
    AlexaAdaptiveBrightnessSwitch,
    AlexaDisplayPowerSwitch,
    async_get_display_state,
    can_probe_display,
    display_registration_is_current,
)
from .helpers import (
    _catch_login_errors,
    _coerce_filter,
    _norm_filter_token,
    add_devices,
    config_entry_config,
    config_entry_option,
    get_account,
    get_account_for_entry_or_email,
    get_account_or_none,
    safe_get,
)
from .services import alarm_days

try:
    from homeassistant.components.switch import SwitchEntity as SwitchDevice
except ImportError:
    from homeassistant.components.switch import SwitchDevice

_LOGGER = logging.getLogger(__name__)


async def async_setup_platform(hass, config, add_devices_callback, discovery_info=None):
    """Set up the Alexa switch platform."""
    config = config or {}
    account = config.get(CONF_EMAIL)
    if account is None and discovery_info:
        account = safe_get(discovery_info, ["config", CONF_EMAIL])
    if account is None:
        raise ConfigEntryNotReady
    include_filter = config.get(CONF_INCLUDE_DEVICES, [])
    exclude_filter = config.get(CONF_EXCLUDE_DEVICES, [])
    account_url = (config or {}).get(CONF_URL)
    if not account_url and discovery_info:
        account_url = safe_get(discovery_info, ["config", CONF_URL])
    account_dict = get_account(hass, account, account_url)
    media_devices = account_dict["devices"]["media_player"]
    entities = account_dict["entities"]
    clients = entities["media_player"]
    login_obj = account_dict["login_obj"]
    _LOGGER.debug("%s: Loading switches", hide_email(account))
    # Resolve prerequisites before submitting anything or modifying switch caches.
    for key, device in media_devices.items():
        if key not in clients or (can_probe_display(device) and login_obj is None):
            raise PlatformNotReady(f"Media player {hide_serial(key)} not ready")

    async def async_submit(candidates, *filters):
        def schedule(selected, update_before_add):
            # HA schedules an add task. Remember the selected instances after the
            # callback returns, even while that task is pending. HA owns the
            # outcome of the task and resets the platform on reload.
            add_devices_callback(selected, update_before_add)
            for entity in selected:
                candidates[id(entity)][1]()

        return await add_devices(
            hide_email(account),
            [entity for entity, _ in candidates.values()],
            schedule,
            *filters,
        )

    async def _probe_displays():
        async def _probe_one(key, device):
            client = clients.get(key)
            if client is None or login_obj is None:
                return key, None
            try:
                state = await async_get_display_state(
                    hass, account_dict, login_obj, device, client
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "%s: Unable to probe display switches: %s",
                    hide_serial(key),
                    err,
                )
                return key, None
            return key, state

        results = await asyncio.gather(
            *(
                _probe_one(key, device)
                for key, device in list(media_devices.items())
                if can_probe_display(device)
            ),
            return_exceptions=True,
        )
        states = {}
        for result in results:
            if isinstance(result, BaseException):
                continue
            key, state = result
            if state is not None:
                states[key] = state
        return states

    # No event-loop suspension between checking the caches and the three
    # submissions below: add_devices invokes the callback synchronously.
    filtered = {}
    switches_by_echo = entities.setdefault("switch", {})
    for key, device in media_devices.items():
        switches = switches_by_echo.setdefault(key, {})
        switch_types = (
            (
                "dnd",
                DNDSwitch,
                safe_get(account_dict, ["devices", "switch", key, "dnd"]),
            ),
            ("shuffle", ShuffleSwitch, "MUSIC_SKILL" in device.get("capabilities", {})),
            ("repeat", RepeatSwitch, "MUSIC_SKILL" in device.get("capabilities", {})),
            (
                "ascending_alarm",
                AscendingAlarmSwitch,
                "ASCENDING_ALARM_VOLUME" in device.get("capabilities", []),
            ),
            (
                "bluetooth",
                BluetoothSwitch,
                "PAIR_BT_SOURCE" in device.get("capabilities", []),
            ),
        )
        for kind, switch_class, supported in switch_types:
            if supported and kind not in switches:
                entity = switch_class(clients[key])
                filtered[id(entity)] = (
                    entity,
                    partial(switches.__setitem__, kind, entity),
                )

    # Keep scheduled plugs and LEDs in the collection the coordinator polls.
    smart_switches = entities.setdefault("smart_switch", [])
    known_ids = {entity.unique_id for entity in smart_switches}
    if account_dict.get("options", {}).get(CONF_EXTENDED_ENTITY_DISCOVERY):
        hue_emulated_enabled = "emulated_hue" in hass.config.as_dict().get(
            "components", set()
        )
        for details in account_dict["devices"].get("smart_switch", []):
            unique_id = details["id"]
            if unique_id in known_ids or (
                details["is_hue_v1"] and hue_emulated_enabled
            ):
                continue
            entity = SmartSwitch(account_dict["coordinator"], login_obj, details)
            filtered[id(entity)] = (entity, partial(smart_switches.append, entity))
            known_ids.add(unique_id)

    leds = {}
    led_include = _coerce_filter(include_filter)
    led_exclude = _coerce_filter(exclude_filter)
    for details in account_dict["devices"].get("aiaqm", []):
        if not details.get("led_indicator_instance"):
            continue
        device_name = _norm_filter_token(details["name"])
        if (led_include and device_name not in led_include) or (
            device_name in led_exclude
        ):
            continue
        unique_id = f"{details['id']}_led_indicator"
        if unique_id in known_ids:
            continue
        entity = LEDIndicatorSwitch(account_dict["coordinator"], login_obj, details)
        leds[id(entity)] = (entity, partial(smart_switches.append, entity))
        known_ids.add(unique_id)

    registration_key = "display_registration_switch"

    async def _register_displays():
        """Probe display settings and add entities after setup returned."""
        display_states = await _probe_displays()
        if not display_states:
            return
        for attempt in range(1, DISPLAY_REGISTRATION_ATTEMPTS + 1):
            if not display_registration_is_current(hass, account, account_dict):
                return
            display = {}
            for key, display_state in display_states.items():
                if getattr(display_state, "_stopped", False) is True:
                    continue
                current = account_dict.get("display_states")
                if current and current.get(key) is not display_state:
                    continue
                switches = switches_by_echo.setdefault(key, {})
                for kind, setting, switch_class in (
                    (
                        "display_power",
                        SETTING_DISPLAY_POWER,
                        AlexaDisplayPowerSwitch,
                    ),
                    (
                        "adaptive_brightness",
                        SETTING_ADAPTIVE_BRIGHTNESS,
                        AlexaAdaptiveBrightnessSwitch,
                    ),
                ):
                    if kind in switches or not display_state.supports(setting):
                        continue
                    entity = switch_class(display_state)
                    display[id(entity)] = (
                        entity,
                        partial(switches.__setitem__, kind, entity),
                    )
            if not display:
                return
            if await async_submit(display):
                return
            if attempt < DISPLAY_REGISTRATION_ATTEMPTS:
                _LOGGER.debug(
                    "%s: Display switches rejected (attempt %s/%s); retrying",
                    hide_email(account),
                    attempt,
                    DISPLAY_REGISTRATION_ATTEMPTS,
                )
                await asyncio.sleep(DISPLAY_REGISTRATION_RETRY_DELAY)
        _LOGGER.warning(
            "%s: Unable to add display switches after %s attempts",
            hide_email(account),
            DISPLAY_REGISTRATION_ATTEMPTS,
        )

    if not await async_submit(filtered, include_filter, exclude_filter):
        return False
    if leds and not await async_submit(leds):
        return False

    # Dashboard discovery has its own retry loop. Check submitted IDs when a
    # waiter runs because another setup may have queued a waiter for the same Echo.
    kids_state = async_get_state(hass, account_dict, login_obj)
    kids_devices = []
    for key, device in media_devices.items():
        if device.get("deviceFamily") not in KIDS_CAPABLE_FAMILIES:
            continue
        device_type = device.get("deviceType")
        if not device_type:
            continue
        client = clients.get(key)
        if client is None:
            # Discovery can add the device after this attempt; the next setup
            # registers its Kids switch once a media-player client exists.
            continue
        kids_state.track(client.device_serial_number, device_type)
        kids_devices.append(
            AmazonKidsSwitch(kids_state, login_obj, client, device_type)
        )

    if kids_devices:

        async def async_add_kids_switches():
            kids_switches = entities["amazon_kids_switch"]
            submitted = {entity.unique_id for entity in kids_switches}
            candidates = {}
            for entity in kids_devices:
                if entity.unique_id not in submitted:
                    candidates[id(entity)] = (
                        entity,
                        partial(kids_switches.append, entity),
                    )
                    submitted.add(entity.unique_id)
            return await async_submit(candidates)

        await kids_state.async_add_when_dashboard(async_add_kids_switches)
        await kids_state.async_start()

    if any(can_probe_display(device) for device in media_devices.values()):
        previous = account_dict.get(registration_key)
        if isinstance(previous, asyncio.Task) and not previous.done():
            previous.cancel()
        display_task = asyncio.create_task(_register_displays())
        account_dict[registration_key] = display_task
        setup_tasks = account_dict.setdefault("display_setup_tasks", set())
        setup_tasks.add(display_task)
        display_task.add_done_callback(setup_tasks.discard)
    return True


async def async_refresh_switches(hass, config, account_dict) -> bool:
    """Refresh an already-forwarded switch platform with current inventory."""
    adder = account_dict.get("switch_add_devices")
    if adder is None:
        return False
    refresh_config = dict(config)
    refresh_config.pop(CONF_PASSWORD, None)
    try:
        return bool(await async_setup_platform(hass, refresh_config, adder))
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "%s: Unable to refresh forwarded switches",
            hide_email(config[CONF_EMAIL]),
        )
        return False


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Set up the Alexa switch platform by config_entry."""
    config = config_entry_config(config_entry)
    if not await async_setup_platform(
        hass, config, async_add_devices, discovery_info=None
    ):
        raise PlatformNotReady("Unable to schedule Alexa switches")
    account = config[CONF_EMAIL]
    account_dict = get_account_for_entry_or_email(hass, config_entry)
    added: set[str] = set()

    @callback
    def update_alarm_switches(event) -> None:
        """Add a switch per repeating alarm and remove those of deleted alarms.

        One-off alarms stay in Amazon's list, turned off, after they ring, so
        only alarms with an existing switch keep one after a recurrence edit.
        """
        if "notifications_refreshed" not in event:
            return
        # The signal is per email, so another entry of the same account can
        # send it before this one has fetched its notifications. Without a
        # snapshot no alarm is known yet, and nothing may be removed.
        if "process_timestamp" not in account_dict.get("notifications", {}):
            return
        # At startup the players are added alongside this platform, so the
        # first snapshot can land before they are. An Echo whose device is
        # already registered gets its switches anyway; a new Echo's alarms
        # wait until its player is added and the next snapshot lands.
        registered = {
            identifier
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), config_entry.entry_id
            )
            for identifier in device.identifiers
        }
        clients = [
            client
            for client in account_dict["entities"]["media_player"].values()
            if client.entity_id or (ALEXA_DOMAIN, client.unique_id) in registered
        ]
        registry = er.async_get(hass)
        alarms = {
            f"{client.unique_id}_alarm_{index}": (client, index)
            for client in clients
            for index, alarm in safe_get(
                account_dict,
                ["notifications", client.device_serial_number, "Alarm"],
                {},
            ).items()
            if alarm_days(alarm)
            or registry.async_get_entity_id(
                "switch", ALEXA_DOMAIN, f"{client.unique_id}_alarm_{index}"
            )
        }
        prefixes = tuple(f"{client.unique_id}_alarm_" for client in clients)
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if (
                entry.domain == "switch"
                and entry.unique_id.startswith(prefixes)
                and entry.unique_id not in alarms
            ):
                registry.async_remove(entry.entity_id)
                added.discard(entry.unique_id)
        new = [
            AlarmSwitch(account_dict, client, index)
            for unique_id, (client, index) in alarms.items()
            if unique_id not in added
        ]
        added.update(switch.unique_id for switch in new)
        async_add_devices(new)

    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{ALEXA_DOMAIN}_{hide_email(account)}"[0:32], update_alarm_switches
        )
    )
    update_alarm_switches({"notifications_refreshed": True})
    if not account_dict.get("account_connected_devices_switch"):
        account_switch = AlexaAccountConnectedDevicesSwitch(config_entry)
        async_add_devices([account_switch], False)
        account_dict["account_connected_devices_switch"] = account_switch
    account_dict["switch_add_devices"] = async_add_devices
    account_dict["account_switch_forwarded"] = True
    return True


async def async_unload_entry(hass, entry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Attempting to unload switch")
    account_dict = get_account_for_entry_or_email(hass, entry)
    for switches in account_dict["entities"]["switch"].values():
        for device in switches.values():
            _LOGGER.debug("Removing %s", device)
            await device.async_remove()
    for kids_switch in account_dict["entities"]["amazon_kids_switch"]:
        await kids_switch.async_remove()
    account_switch = account_dict.pop("account_connected_devices_switch", None)
    if account_switch is not None and getattr(account_switch, "hass", None) is not None:
        await account_switch.async_remove()
    return True


class AlexaAccountConnectedDevicesSwitch(SwitchDevice):
    """Toggle discovery of devices exposed by Alexa for an account."""

    _attr_has_entity_name = True
    _attr_translation_key = "connected_devices"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:devices"
    _attr_should_poll = False

    def __init__(self, config_entry):
        """Initialize the account-level discovery switch."""
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_connected_devices"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={account_device_identifier(config_entry)},
        )

    def _runtime_data(self):
        """Return the owning config entry's runtime data, if available."""
        return getattr(self._config_entry, "runtime_data", None)

    def _applied_value(self) -> bool:
        """Return the preference currently applied by the loaded entry."""
        runtime = self._runtime_data()
        if runtime is not None:
            options = runtime.get("options")
            if isinstance(options, dict) and CONF_EXTENDED_ENTITY_DISCOVERY in options:
                return bool(options[CONF_EXTENDED_ENTITY_DISCOVERY])
        # Without attached runtime data no saved change has been confirmed as
        # applied yet; report the default instead of the saved preference.
        return bool(DEFAULT_EXTENDED_ENTITY_DISCOVERY)

    @property
    def is_on(self) -> bool:
        """Return whether discovery is currently applied."""
        return self._applied_value()

    @property
    def extra_state_attributes(self) -> dict:
        """Expose a pending target or failed reload without hiding applied state."""
        desired = bool(
            config_entry_option(
                self._config_entry,
                CONF_EXTENDED_ENTITY_DISCOVERY,
                DEFAULT_EXTENDED_ENTITY_DISCOVERY,
            )
        )
        applied = self._applied_value()
        if desired == applied:
            return {}
        attributes = {"pending_state": "on" if desired else "off"}
        runtime = self._runtime_data()
        if runtime is not None and runtime.get(CONNECTED_DEVICES_RELOAD_FAILED):
            attributes["reload_failed"] = True
        return attributes

    async def async_turn_on(self, **kwargs) -> None:
        """Enable connected-device discovery."""
        await self._set_connected_devices(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Disable connected-device discovery."""
        await self._set_connected_devices(False)

    async def _set_connected_devices(self, enabled: bool) -> None:
        """Persist or retry the preference; state follows the applied value."""
        desired = bool(
            config_entry_option(
                self._config_entry,
                CONF_EXTENDED_ENTITY_DISCOVERY,
                DEFAULT_EXTENDED_ENTITY_DISCOVERY,
            )
        )
        applied = self._applied_value()
        if desired == enabled and applied == enabled:
            return
        if desired != enabled:
            self.hass.config_entries.async_update_entry(
                self._config_entry,
                options={
                    **self._config_entry.options,
                    CONF_EXTENDED_ENTITY_DISCOVERY: enabled,
                },
            )
            self.async_write_ha_state()
            return
        # The desired value is already saved; retry applying it after a failed
        # reload without requiring another config entry change.
        from . import update_listener

        await update_listener(self.hass, self._config_entry)


class AlexaMediaSwitch(SwitchDevice, AlexaMedia):
    """Representation of a Alexa Media switch."""

    _attr_has_entity_name = True

    def __init__(
        self,
        client,
        switch_property: str,
        switch_function: str,
        unique_id_suffix: str = "switch",
    ):
        """Initialize the Alexa Switch device."""
        # Class info
        self._client = client
        self._unique_id_suffix = unique_id_suffix
        self._switch_property = switch_property
        self._switch_function = switch_function
        super().__init__(client, client._login)

    async def async_added_to_hass(self):
        """Store register state change callback."""
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        # Register event handler on bus
        self._listener = async_dispatcher_connect(
            self.hass,
            f"{ALEXA_DOMAIN}_{hide_email(self.email)}"[0:32],
            self._handle_event,
        )

    async def async_will_remove_from_hass(self):
        """Prepare to remove entity."""
        # Register event handler on bus
        self._listener()

    def _handle_event(self, event):
        """Handle events.

        This will update PUSH_MEDIA_QUEUE_CHANGE events to see if the switch
        should be updated.
        """
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        if "queue_state" in event:
            queue_state = event["queue_state"]
            if (
                queue_state["dopplerId"]["deviceSerialNumber"]
                == self._client.device_serial_number
            ):
                self.schedule_update_ha_state()

    @_catch_login_errors
    async def _set_switch(self, state, **kwargs):
        # pylint: disable=unused-argument
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        success = await getattr(self.alexa_api, self._switch_function)(state)
        # if function returns success, make immediate state change
        if success:
            setattr(self._client, self._switch_property, state)
            _LOGGER.debug(
                "Setting %s to %s",
                self.name,
                getattr(self._client, self._switch_property),
            )
            self.schedule_update_ha_state()
        elif self.should_poll:
            # if we need to poll, refresh media_client
            _LOGGER.debug(
                "Requesting update of %s due to %s switch to %s",
                self._client,
                self._unique_id_suffix,
                state,
            )
            await self._client.async_update()

    @property
    def is_on(self):
        """Return true if on."""
        return self.available and getattr(self._client, self._switch_property)

    async def async_turn_on(self, **kwargs):
        """Turn on switch."""
        await self._set_switch(True, **kwargs)

    async def async_turn_off(self, **kwargs):
        """Turn off switch."""
        await self._set_switch(False, **kwargs)

    @property
    def available(self):
        """Return the availability of the switch."""
        return (
            self._client.available
            and getattr(self._client, self._switch_property) is not None
        )

    @property
    def assumed_state(self):
        """Return whether the state is an assumed_state."""
        return self._client.assumed_state

    @property
    def unique_id(self):
        """Return the unique ID."""
        return self._client.unique_id + "_" + self._unique_id_suffix

    @property
    def device_class(self):
        """Return the device_class of the switch."""
        return "switch"

    @property
    def hidden(self):
        """Return whether the switch should be hidden from the UI."""
        return not self.available

    @property
    def should_poll(self):
        """Return the polling state."""
        return True

    @_catch_login_errors
    async def async_update(self):
        """Update state."""
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        try:
            self.schedule_update_ha_state()
        except NoEntitySpecifiedError:
            pass  # we ignore this due to a harmless startup race condition

    @property
    def device_info(self):
        """Return device_info for device registry."""
        return {
            "identifiers": {(ALEXA_DOMAIN, self._client.unique_id)},
        }

    @property
    def icon(self):
        """Return the icon of the switch."""
        return self._icon()

    def _icon(self, on=None, off=None):  # pylint: disable=invalid-name
        return on if self.is_on else off


class BluetoothSwitch(SwitchDevice, AlexaMedia):
    """Connect or disconnect the Echo's Bluetooth audio source."""

    _attr_has_entity_name = True
    _attr_translation_key = "bluetooth"

    def __init__(self, client):
        """Initialize the Bluetooth switch."""
        self._client = client
        self._attr_unique_id = f"{client.unique_id}_bluetooth"
        self._attr_device_info = {
            "identifiers": {(ALEXA_DOMAIN, client.unique_id)},
        }
        super().__init__(client, client._login)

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
        """Refresh the switch after a media or availability event."""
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

    @property
    def available(self):
        """Return whether the Echo is available with a paired Bluetooth source."""
        return bool(
            self._client.available
            and any(source != LOCAL_SPEAKER for source in self._client.source_list)
        )

    @property
    def is_on(self):
        """Return whether a Bluetooth audio source is connected."""
        return self._client._has_connected_bluetooth_source

    @property
    def assumed_state(self):
        """Return whether the state is assumed."""
        return self._client.assumed_state

    @property
    def icon(self):
        """Return a Bluetooth icon matching the state."""
        return "mdi:bluetooth" if self.is_on else "mdi:bluetooth-off"

    @property
    def _connected_source(self):
        """Return the connected source from the latest Bluetooth snapshot."""
        if not self.is_on:
            return None
        source = self._client._get_source()
        sources = [s for s in self._client.source_list if s != LOCAL_SPEAKER]
        return source if source in sources else None

    @property
    def extra_state_attributes(self):
        """Return the connected and paired Bluetooth devices."""
        sources = [s for s in self._client.source_list if s != LOCAL_SPEAKER]
        return {
            "connected_device": self._connected_source,
            "paired_devices": sources,
        }

    async def async_turn_on(self, **kwargs):
        """Connect the first paired Bluetooth source."""
        # Suppress only when both signals agree, so a pending or failed
        # command can still be retried before the next Bluetooth event.
        if self.is_on and self._client.source not in (None, LOCAL_SPEAKER):
            return
        sources = [s for s in self._client.source_list if s != LOCAL_SPEAKER]
        if not sources:
            raise HomeAssistantError(
                f"No paired Bluetooth audio source is available for "
                f"{self._client.device_name}"
            )
        await self._client.async_select_source(sources[0])
        self.schedule_update_ha_state()

    async def async_turn_off(self, **kwargs):
        """Disconnect the current Bluetooth source."""
        # Suppress only when both signals agree, so a pending or failed
        # command can still be retried before the next Bluetooth event.
        if not self.is_on and self._client.source in (None, LOCAL_SPEAKER):
            return
        await self._client.async_select_source(LOCAL_SPEAKER)
        self.schedule_update_ha_state()

    async def async_update(self):
        """Publish the source already read by the media player."""
        try:
            self.schedule_update_ha_state()
        except NoEntitySpecifiedError:
            pass


class DNDSwitch(AlexaMediaSwitch):
    """Representation of a Alexa Media Do Not Disturb switch."""

    _attr_translation_key = "do_not_disturb"

    def __init__(self, client):
        """Initialize the Alexa Switch."""
        # Class info
        super().__init__(
            client,
            "dnd_state",
            "set_dnd_state",
            "do not disturb",  # Keep original suffix for backward compatibility
        )

    @property
    def icon(self):
        """Return the icon of the switch."""
        return super()._icon("mdi:minus-circle", "mdi:minus-circle-off")

    def _handle_event(self, event):
        """Handle events."""
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        if "dnd_update" in event:
            url = event.get("url")
            if url and url != getattr(self._client._login, "url", url):
                return
            result = list(
                filter(
                    lambda x: x["deviceSerialNumber"]
                    == self._client.device_serial_number,
                    event["dnd_update"],
                )
            )
            if result:
                state = result[0]["enabled"] is True
                if state != self.is_on:
                    _LOGGER.debug("Detected %s changed to %s", self, state)
                    setattr(self._client, self._switch_property, state)
                    self.schedule_update_ha_state()


class ShuffleSwitch(AlexaMediaSwitch):
    """Representation of a Alexa Media Shuffle switch."""

    _attr_translation_key = "shuffle"

    def __init__(self, client):
        """Initialize the Alexa Switch."""
        # Class info
        super().__init__(client, "shuffle", "shuffle", "shuffle")

    @property
    def icon(self):
        """Return the icon of the switch."""
        return super()._icon("mdi:shuffle", "mdi:shuffle-disabled")


class RepeatSwitch(AlexaMediaSwitch):
    """Representation of a Alexa Media Repeat switch."""

    _attr_translation_key = "repeat"

    def __init__(self, client):
        """Initialize the Alexa Switch."""
        # Class info
        super().__init__(client, "repeat_state", "repeat", "repeat")

    @property
    def icon(self):
        """Return the icon of the switch."""
        return super()._icon("mdi:repeat", "mdi:repeat-off")


class AscendingAlarmSwitch(SwitchDevice, AlexaMedia):
    """Representation of an Alexa ascending alarm switch."""

    _attr_has_entity_name = True
    _attr_translation_key = "ascending_alarm"
    _attr_icon = "mdi:alarm-plus"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, client):
        """Initialize the Alexa switch."""
        self._client = client
        self._attr_unique_id = f"{client.unique_id}_ascending_alarm"
        self._attr_device_info = {"identifiers": {(ALEXA_DOMAIN, client.unique_id)}}
        super().__init__(client, client._login)

    @property
    def _device(self) -> dict:
        return get_account(
            self.hass, self.email, getattr(getattr(self, "_login", None), "url", None)
        )["devices"]["media_player"].get(self._client.device_serial_number, {})

    @property
    def available(self):
        """Return the availability of the switch."""
        return self._client.available and self.is_on is not None

    @property
    def is_on(self):
        """Return true if alarms start quietly and get louder."""
        return self._device.get("ascending_alarm")

    @_catch_login_errors
    async def _set_ascending_alarm(self, enabled: bool) -> None:
        device = self._device
        if not await AlexaAPI.set_ascending_alarm(
            self._login,
            self._client.device_serial_number,
            device["deviceType"],
            enabled,
        ):
            raise HomeAssistantError(
                f"Could not set ascending alarm on {self._client.device_name}"
            )
        device["ascending_alarm"] = enabled
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        """Turn on ascending alarm."""
        await self._set_ascending_alarm(True)

    async def async_turn_off(self, **kwargs):
        """Turn off ascending alarm."""
        await self._set_ascending_alarm(False)


class SmartSwitch(CoordinatorEntity, SwitchDevice):
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator, login, details):
        """Initialize alexa light entity."""
        super().__init__(coordinator)
        self.alexa_entity_id = details["id"]
        self._name = details["name"]
        self._login = login

        # Store the requested state from the last call to _set_state
        # This is so that no new network call is needed just to get values that are already known
        # This is useful because refreshing the full state can take a bit when many switches are in play.
        # Especially since Alexa actually polls the switches and that appears to be error-prone with some Zigbee lights.
        # That delay(1-5s in practice) causes the UI controls to jump all over the place after _set_state
        self._requested_state_at = None  # When was state last set in UTC
        self._requested_power = None

    @property
    def device_name(self):
        """Return name."""
        return self._name

    @property
    def device_info(self):
        """Return device information for the smart switch."""
        return {
            "identifiers": {(ALEXA_DOMAIN, self.alexa_entity_id)},
            "name": self._name,
        }

    @property
    def unique_id(self):
        """Return unique id."""
        return self.alexa_entity_id

    @property
    def available(self) -> bool:
        """Return whether switch is available."""
        return super().available and parse_availability_from_coordinator(
            self.coordinator, self.alexa_entity_id
        )

    @property
    def is_on(self):
        """Return whether on."""
        power = parse_power_from_coordinator(
            self.coordinator, self.alexa_entity_id, self._requested_state_at
        )
        if power is None:
            return self._requested_power if self._requested_power is not None else False
        return power == "ON"

    @property
    def assumed_state(self) -> bool:
        """Return whether state is assumed."""
        last_refresh_success = (
            self.coordinator.data and self.alexa_entity_id in self.coordinator.data
        )
        return not last_refresh_success

    async def _set_state(self, power_on: bool) -> None:
        response = await AlexaAPI.set_light_state(
            self._login,
            self.alexa_entity_id,
            power_on,
        )

        if control_refused(response):
            # If something failed any state is possible, fallback to a full refresh
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"Alexa did not accept the switch command for {self._name}"
            )

        self._requested_power = power_on
        self._requested_state_at = datetime.datetime.now(
            datetime.timezone.utc
        )  # must be set last so that previous getters work properly
        self.schedule_update_ha_state()

        # Confirm quickly, but debounce to avoid spamming across multiple entities.
        account = get_account_or_none(
            self.hass, self._login.email, getattr(self._login, "url", None)
        )
        if account:
            debouncer = account.get("confirm_refresh_debouncer")
            if debouncer:
                await debouncer.async_call()

    async def async_turn_on(self, **kwargs):
        """Turn on."""
        await self._set_state(True)

    async def async_turn_off(self, **kwargs):  # pylint:disable=unused-argument
        """Turn off."""
        await self._set_state(False)


class LEDIndicatorSwitch(CoordinatorEntity, SwitchDevice):
    """The writable LED toggle advertised by an Amazon Air Quality Monitor."""

    _attr_has_entity_name = True
    _attr_name = "LED Indicator"
    _attr_icon = "mdi:led-on"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, login, details):
        """Bind control and state to the discovered AQM capability."""
        super().__init__(coordinator)
        self._login = login
        self.alexa_entity_id = details["id"]
        self._instance = details["led_indicator_instance"]
        self._endpoint_id = None
        self._attr_unique_id = f"{self.alexa_entity_id}_led_indicator"
        serial = details["device_serial"]
        self._attr_device_info = {
            "identifiers": {(ALEXA_DOMAIN, serial)},
            "serial_number": serial,
            "manufacturer": "Amazon",
            "model": "Indoor Air Quality Monitor",
            "name": details["name"],
        }

    @property
    def is_on(self):
        """Read only this instance; an absent state remains unknown."""
        state = parse_value_from_coordinator(
            self.coordinator,
            self.alexa_entity_id,
            "Alexa.ToggleController",
            "toggleState",
            instance=self._instance,
        )
        return state == "ON" if state in ("ON", "OFF") else None

    @property
    def available(self):
        """Require successful polling and a known LED state."""
        return super().available and self.is_on is not None

    @_catch_login_errors
    async def _set_state(self, power_on):
        try:
            if self._endpoint_id is None:
                self._endpoint_id = await resolve_endpoint_id(
                    self._login, self.alexa_entity_id
                )
            await set_led_state(
                self._login, self._endpoint_id, self._instance, power_on
            )
        except Exception:  # pylint: disable=broad-except
            # Re-resolve on the next attempt; preserve the original error.
            self._endpoint_id = None
            raise
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs):
        """Enable the indicator."""
        await self._set_state(True)

    async def async_turn_off(self, **kwargs):
        """Disable the indicator."""
        await self._set_state(False)


class AmazonKidsSwitch(SwitchDevice):
    """Amazon Kids (child mode) switch for an Echo device.

    Turning it on assigns the Echo to a child profile: the one currently
    assigned, else the last one used for that device, else the household's
    first child. Use the "Amazon Kids child" select to pick a specific child.
    """

    _attr_has_entity_name = True
    _attr_name = "Amazon Kids"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:account-child"
    _attr_should_poll = False

    def __init__(self, kids_state, login, client, device_type: str) -> None:
        """Initialize the Amazon Kids switch."""
        self._kids = kids_state
        self._login = login
        self._client = client
        self._serial = client.device_serial_number
        self._device_type = device_type

    @property
    def unique_id(self):
        """Return the unique id, scoped to the account like the media player."""
        return f"{self._client.unique_id}_amazon_kids_switch"

    @property
    def is_on(self):
        """Return whether Amazon Kids is active."""
        return self._kids.state(self._serial)["kids"]

    @property
    def available(self):
        """Return whether the state is known."""
        return self._kids.state(self._serial)["kids"] is not None

    @property
    def device_info(self):
        """Attach to the Echo device."""
        return {
            "identifiers": {(ALEXA_DOMAIN, self._client.unique_id)},
        }

    async def async_added_to_hass(self):
        """Subscribe to shared Amazon Kids state updates."""
        self.async_on_remove(self._kids.async_add_listener(self.async_write_ha_state))

    @_catch_login_errors
    async def async_turn_on(self, **kwargs):
        """Assign the Echo to a child profile."""
        child_id = self._kids.default_child_id(self._serial)
        if not child_id:
            raise HomeAssistantError(
                "No Amazon Kids child profile found for this Amazon account"
            )
        await AlexaAPI.enable_child_mode(
            self._login, self._serial, self._device_type, child_id
        )
        await self._kids.async_refresh()

    @_catch_login_errors
    async def async_turn_off(self, **kwargs):
        """Release the Echo from its child profile."""
        await AlexaAPI.disable_child_mode(self._login, self._serial, self._device_type)
        await self._kids.async_refresh()


class AlarmSwitch(SwitchDevice):
    """A repeating Echo alarm, on while it's enabled."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:alarm"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, account_dict, client, index: str) -> None:
        """Initialize the alarm switch."""
        self._account_dict = account_dict
        self._client = client
        self._index = index
        self._attr_unique_id = f"{client.unique_id}_alarm_{index}"
        self._attr_device_info = {"identifiers": {(ALEXA_DOMAIN, client.unique_id)}}
        self._attr_name = f"Alarm {self._time}"
        # What the last toggle set, until the next notifications refresh.
        self._pending: bool | None = None

    @property
    def _alarm(self) -> dict:
        return safe_get(
            self._account_dict,
            ["notifications", self._client.device_serial_number, "Alarm", self._index],
            {},
        )

    @property
    def _time(self) -> str:
        return (self._alarm.get("originalTime") or "")[:5]

    @property
    def available(self):
        """Return whether the alarm still exists."""
        return self._client.available and bool(self._alarm)

    @property
    def is_on(self):
        """Return whether the alarm is enabled."""
        if self._pending is not None:
            return self._pending
        return self._alarm.get("status") in ("ON", "SNOOZED")

    @property
    def extra_state_attributes(self):
        """Return the alarm's id, time and repeat days."""
        return {
            "alarm_id": self._alarm.get("id"),
            "time": self._time,
            "days": alarm_days(self._alarm),
        }

    async def async_added_to_hass(self):
        """Follow the notifications snapshot and the Echo's availability."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{ALEXA_DOMAIN}_{hide_email(self._client._login.email)}"[0:32],
                self._handle_event,
            )
        )

    @callback
    def _handle_event(self, event):
        if "notifications_refreshed" in event:
            self._pending = None
            if self._alarm:
                # The time can be changed in the Alexa app, keeping the alarm.
                self._attr_name = f"Alarm {self._time}"
        # Other events can mean the Echo went offline or came back.
        self.schedule_update_ha_state()

    async def _set_alarm(self, service: str, state: bool) -> None:
        if not self._client.entity_id:
            raise HomeAssistantError(
                f"{self._client.device_name} is not loaded yet; try again in a moment"
            )
        await self.hass.services.async_call(
            ALEXA_DOMAIN,
            service,
            {ATTR_ENTITY_ID: self._client.entity_id, ATTR_ALARM_ID: self._index},
            blocking=True,
            context=self._context,
        )
        self._pending = state
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        """Enable the alarm."""
        await self._set_alarm(SERVICE_ENABLE_ALARM, True)

    async def async_turn_off(self, **kwargs):
        """Disable the alarm."""
        await self._set_alarm(SERVICE_DISABLE_ALARM, False)
