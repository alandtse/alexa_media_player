from homeassistant.const import CONF_URL

"""
Alexa Devices Lights.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from contextlib import AsyncExitStack
import datetime
from functools import partial
import logging
from math import sqrt
from time import monotonic
from typing import Optional

from alexapy import AlexaAPI, hide_serial
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.color import (
    color_hs_to_RGB,
    color_hsb_to_RGB,
    color_name_to_rgb,
    color_RGB_to_hs,
)

from . import (
    CONF_EMAIL,
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_DEVICES,
    DOMAIN as ALEXA_DOMAIN,
    hide_email,
)
from .alexa_entity import (
    _RETAINED_SAMPLE_TTL,
    capability_sample_key,
    capability_sample_time,
    control_refused,
    is_cap_state_still_acceptable,
    is_light_color_sample,
    nested_color_brightness,
    parse_availability_from_coordinator,
    parse_brightness_from_coordinator,
    parse_color_from_coordinator,
    parse_color_temp_from_coordinator,
    parse_power_from_coordinator,
    preferred_colors,
    valid_alexa_brightness,
)
from .const import CONF_EXTENDED_ENTITY_DISCOVERY
from .helpers import (
    add_devices,
    config_entry_config,
    get_account,
    get_account_for_entry_or_email,
    get_account_or_none,
    safe_get,
)
from .smart_home_control import (
    async_control_gql,
    control_endpoint_pending,
    control_owner,
    refresh_after_refusal,
    verify_legacy_control_owner,
)

_LOGGER = logging.getLogger(__name__)

LOCAL_TIMEZONE = datetime.datetime.now(datetime.timezone.utc).astimezone().tzinfo


def _sample_after_request(sample, since, before, *, seen=None, dispatched=None):
    """Keep known stale samples out even after the optimistic display TTL."""
    if sample is None or sample.get("value") is None:
        return False
    if since is None:
        return True
    sampled_at = capability_sample_time(sample)
    if sampled_at is not None:
        return sampled_at > since
    # An unchanged retained sample is not a new observation.
    if sample is before:
        return False
    if dispatched is not None:
        # Without poll metadata there is no proof of a post-dispatch observation.
        return seen is not None and seen[0] > dispatched
    return is_cap_state_still_acceptable(sample, since)


def _observation_expired(seen):
    return (
        seen is not None
        and seen[1] > 0
        and (monotonic() - seen[0] > _RETAINED_SAMPLE_TTL.total_seconds())
    )


async def async_setup_platform(hass, config, add_devices_callback, discovery_info=None):
    """Set up the Alexa sensor platform."""
    devices: list[LightEntity] = []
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
    include_filter = config.get(CONF_INCLUDE_DEVICES, [])
    exclude_filter = config.get(CONF_EXCLUDE_DEVICES, [])
    coordinator = account_dict["coordinator"]
    hue_emulated_enabled = "emulated_hue" in hass.config.as_dict().get(
        "components", set()
    )
    light_entities = safe_get(account_dict, ["devices", "light"], [])
    if light_entities and account_dict["options"].get(CONF_EXTENDED_ENTITY_DISCOVERY):
        for light_entity in light_entities:
            if not (light_entity["is_hue_v1"] and hue_emulated_enabled):
                _LOGGER.debug(
                    "Creating entity %s for a light with name %s",
                    hide_serial(light_entity["id"]),
                    light_entity["name"],
                )
                light = AlexaLight(coordinator, account_dict["login_obj"], light_entity)
                account_dict["entities"]["light"].append(light)
                devices.append(light)
            else:
                _LOGGER.debug(
                    "Light '%s' has not been added because it may originate from emulated_hue",
                    light_entity["name"],
                )

    return await add_devices(
        hide_email(account),
        devices,
        add_devices_callback,
        include_filter,
        exclude_filter,
    )


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Set up the Alexa sensor platform by config_entry."""
    return await async_setup_platform(
        hass, config_entry_config(config_entry), async_add_devices, discovery_info=None
    )


async def async_unload_entry(hass, entry) -> bool:
    """Unload a config entry."""
    account_dict = get_account_for_entry_or_email(hass, entry)
    _LOGGER.debug("Attempting to unload lights")
    for light in account_dict["entities"]["light"]:
        await light.async_remove()
    return True


def color_modes(details) -> list:
    """Return list of color modes."""
    if details["color"] and details["color_temperature"]:
        return [ColorMode.HS, ColorMode.COLOR_TEMP]
    if details["color"]:
        return [ColorMode.HS]
    if details["color_temperature"]:
        return [ColorMode.COLOR_TEMP]
    if details["brightness"]:
        return [ColorMode.BRIGHTNESS]
    return [ColorMode.ONOFF]


class AlexaLight(CoordinatorEntity, LightEntity):
    """A light controlled by an Echo."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator, login, details):
        """Initialize alexa light entity."""
        super().__init__(coordinator)
        self.alexa_entity_id = details["id"]
        self._name = details["name"]
        self._login = login
        self._attr_supported_color_modes = color_modes(details)
        self._attr_min_color_temp_kelvin = 2200
        self._attr_max_color_temp_kelvin = 6500

        # Store the requested state from the last call to _set_state
        # This is so that no new network call is needed just to get values that are already known
        # This is useful because refreshing the full state can take a bit when many lights are in play.
        # Especially since Alexa actually polls the lights and that appears to be error-prone with some Zigbee lights.
        # That delay(1-5s in practice) causes the UI controls to jump all over the place after _set_state
        self._requested_state_at = None  # When was state last set in UTC
        self._requested_power = None
        self._command_lock = asyncio.Lock()
        self._requested_ha_brightness = None
        self._requested_brightness_at = None
        self._requested_color_at = None
        self._requested_kelvin = None
        self._requested_hs = None
        self._observed_brightness = None
        self._observed_hs = None
        self._observed_kelvin = None
        # GraphQL colour payloads and display share the same readback cutoff.
        self._brightness_before_request = ()
        self._brightness_requested_monotonic = None
        self._color_brightness = None
        self._color_brightness_observation = None
        self._control_owner = None
        self._power_owner_changed = False
        self._accepted_color_brightness = None
        self._color_before_request = None
        self._color_requested_monotonic = None

    @property
    def device_name(self):
        """Return name."""
        return self._name

    @property
    def device_info(self):
        """Return device information for the light."""
        return {
            "identifiers": {(ALEXA_DOMAIN, self.alexa_entity_id)},
            "name": self._name,
        }

    @property
    def unique_id(self):
        """Return unique id."""
        return self.alexa_entity_id

    @property
    def color_mode(self):
        """Return color mode."""
        if (
            ColorMode.HS in self._attr_supported_color_modes
            and ColorMode.COLOR_TEMP in self._attr_supported_color_modes
        ):
            hs_color = self.hs_color
            if hs_color is None or (hs_color[0] == 0 and hs_color[1] == 0):
                # (0,0) is white. When white, color temp is the better plan.
                return ColorMode.COLOR_TEMP
            return ColorMode.HS
        return self._attr_supported_color_modes[0]

    @property
    def available(self) -> bool:
        """Return whether the light is available."""
        return (
            super().available
            and not control_endpoint_pending(self)
            and parse_availability_from_coordinator(
                self.coordinator, self.alexa_entity_id
            )
        )

    @property
    def is_on(self):
        """Return whether on."""
        self._sync_control_owner()
        power = parse_power_from_coordinator(
            self.coordinator, self.alexa_entity_id, self._requested_state_at
        )
        if power is None:
            if self._requested_power is not None:
                return self._requested_power
            return None if self._power_owner_changed else False
        return power == "ON"

    @property
    def brightness(self):
        """Return brightness."""
        self._sync_control_owner()
        account = (
            get_account_or_none(
                self.hass, self._login.email, getattr(self._login, "url", None)
            )
            if self.hass is not None
            else None
        )
        if (
            ColorMode.HS in self._attr_supported_color_modes
            and account is not None
            and any(
                row["legacyAppliance"]["entityId"] == self.alexa_entity_id
                for row in (account.get("control_endpoint_snapshot") or (None, []))[1]
            )
        ):
            _, level = self._color_brightness_sample()
            bright = round(level * 255) if level is not None else None
        else:
            bright = alexa_brightness_to_ha(
                parse_brightness_from_coordinator(
                    self.coordinator,
                    self.alexa_entity_id,
                    self._requested_brightness_at,
                )
            )
        if bright is None:
            if self._observed_brightness is not None:
                return self._observed_brightness
            return self._requested_ha_brightness
        return bright

    def _sample(self, namespace, name):
        return next(
            (
                sample
                for sample in (self.coordinator.data or {}).get(
                    self.alexa_entity_id, ()
                )
                if sample.get("namespace") == namespace and sample.get("name") == name
            ),
            None,
        )

    def _brightness_sample(self):
        return self._sample("Alexa.BrightnessController", "brightness")

    def _hs_sample(self):
        return self._sample("Alexa.ColorController", "color")

    def _observation(self, sample):
        observations = getattr(self.coordinator, "entity_sample_observations", None)
        if sample is not None and isinstance(observations, dict):
            return observations.get(
                (self.alexa_entity_id, capability_sample_key(sample))
            )
        return None

    def _brightness_observations(self):
        observations = getattr(self.coordinator, "light_brightness_observations", None)
        if isinstance(observations, dict) and self.alexa_entity_id in observations:
            return observations[self.alexa_entity_id].values()
        return tuple(
            (sample, self._observation(sample) or (0.0, 0))
            for sample in (self._brightness_sample(), self._hs_sample())
            if sample is not None
        )

    def _sync_control_owner(self):
        owner = control_owner(self)
        if owner is None:
            return
        if self._control_owner is not None and owner != self._control_owner:
            self._requested_power = None
            self._requested_state_at = None
            self._power_owner_changed = True
            self._color_brightness = None
            self._color_brightness_observation = None
            self._accepted_color_brightness = None
            self._requested_ha_brightness = None
            self._observed_brightness = None
            self._requested_brightness_at = None
            self._brightness_before_request = ()
            self._brightness_requested_monotonic = None
            self._requested_hs = None
            self._requested_kelvin = None
            self._observed_hs = None
            self._observed_kelvin = None
            self._requested_color_at = None
            self._color_before_request = None
            self._color_requested_monotonic = None
        self._control_owner = owner

    def _color_brightness_sample(self):
        self._sync_control_owner()
        candidates = list(self._brightness_observations())
        if self._color_brightness_observation is not None:
            candidates.append(self._color_brightness_observation)
        dated = []
        undated = []
        for sample, seen in candidates:
            if _observation_expired(seen) or not _sample_after_request(
                sample,
                self._requested_brightness_at,
                next(
                    (
                        prior
                        for prior in self._brightness_before_request
                        if prior is sample
                    ),
                    None,
                ),
                seen=seen if seen[1] else None,
                dispatched=self._brightness_requested_monotonic,
            ):
                continue
            dedicated = sample["namespace"] == "Alexa.BrightnessController"
            if dedicated:
                brightness = sample["value"]
                level = brightness / 100 if valid_alexa_brightness(brightness) else None
            else:
                level = nested_color_brightness(sample)
            if level is None:
                continue
            sampled_at = capability_sample_time(sample)
            candidate = ((sample, seen), level)
            if sampled_at is not None:
                dated.append(((sampled_at, seen[1], dedicated), candidate))
            else:
                undated.append(((seen[1], dedicated), candidate))

        # Mixed timestamp and poll-sequence comparisons are not transitive.
        newest_dated = max(dated, key=lambda item: item[0], default=None)
        newest_undated = max(undated, key=lambda item: item[0], default=None)
        if newest_dated is not None and (
            newest_undated is None or newest_dated[0][1:] >= newest_undated[0]
        ):
            return newest_dated[1]
        if newest_undated is not None:
            return newest_undated[1]
        level = self._accepted_color_brightness
        return None, level

    def _color_samples(self):
        return (
            self._hs_sample(),
            self._sample(
                "Alexa.ColorTemperatureController", "colorTemperatureInKelvin"
            ),
        )

    def _confirmed_colors(self):
        """Read eligible GraphQL color properties, including mode transitions."""

        observations = getattr(self.coordinator, "light_color_observations", None)
        retained = (
            observations.get(self.alexa_entity_id)
            if isinstance(observations, dict)
            else None
        )
        if retained is None:
            candidates = (
                (sample, self._observation(sample) or (0.0, 0))
                for sample in self._color_samples()
                if sample is not None
            )
        else:
            candidates = retained.values()

        old_color, old_temperature = self._color_before_request
        eligible = []
        for sample, seen in candidates:
            is_hs = sample["name"] == "color"
            mode = ColorMode.HS if is_hs else ColorMode.COLOR_TEMP
            if (
                mode not in self._attr_supported_color_modes
                or not is_light_color_sample(sample)
                or _observation_expired(seen)
                or not _sample_after_request(
                    sample,
                    self._requested_color_at,
                    old_color if is_hs else old_temperature,
                    seen=seen if seen[1] else None,
                    dispatched=self._color_requested_monotonic,
                )
            ):
                continue
            eligible.append((sample, seen))

        selected = {sample["name"]: sample for sample, _ in preferred_colors(eligible)}
        color = selected.get("color")
        temperature = selected.get("colorTemperatureInKelvin")
        hs = None
        if color is not None:
            value = color["value"]
            hs = hsb_to_alexa_color(
                (value.get("hue", 0), value.get("saturation", 0), 1)
            )[0]
        kelvin = (
            kelvin_to_alexa(temperature["value"])[0]
            if temperature is not None
            else None
        )
        if hs == (0, 0) and kelvin is None:
            # A white HS reading still uses the temperature mode on a dual-mode light.
            kelvin = self._requested_kelvin
        return hs, kelvin

    @callback
    def _handle_coordinator_update(self):
        self._sync_control_owner()
        if ColorMode.HS in self._attr_supported_color_modes:
            self._color_brightness_observation, self._color_brightness = (
                self._color_brightness_sample()
            )
            if (
                self._color_brightness_observation is not None
                and self._accepted_color_brightness is not None
            ):
                self._accepted_color_brightness = self._color_brightness
        if self._color_before_request is not None:
            hs, kelvin = self._confirmed_colors()
            if hs is not None or kelvin is not None:
                # Keep the confirmed mode if a later poll omits both properties.
                self._requested_hs = hs
                self._requested_kelvin = kelvin
        elif self._observed_hs is not None or self._observed_kelvin is not None:
            hs, kelvin = self._observed_color_readback()
            if hs is not None or kelvin is not None:
                self._observed_hs = hs
                self._observed_kelvin = kelvin
        super()._handle_coordinator_update()

    def _observed_color_readback(self):
        hsb = (
            parse_color_from_coordinator(
                self.coordinator, self.alexa_entity_id, self._requested_color_at
            )
            if ColorMode.HS in self._attr_supported_color_modes
            else None
        )
        kelvin = (
            parse_color_temp_from_coordinator(
                self.coordinator, self.alexa_entity_id, self._requested_color_at
            )
            if ColorMode.COLOR_TEMP in self._attr_supported_color_modes
            else None
        )
        hs = hsb_to_alexa_color(hsb)[0] if hsb is not None else None
        if hs == (0, 0) and kelvin is None:
            kelvin = self._observed_kelvin or self._requested_kelvin
        return hs, kelvin_to_alexa(kelvin)[0]

    @property
    def color_temp_kelvin(self):
        """Return color temperature."""
        self._sync_control_owner()
        if self._color_before_request is not None:
            hs, kelvin = self._confirmed_colors()
            if hs is not None or kelvin is not None:
                return kelvin
            return self._requested_kelvin
        hs, kelvin = self._observed_color_readback()
        if hs is not None or kelvin is not None:
            return kelvin
        return (
            self._observed_kelvin
            if self._observed_kelvin is not None
            else self._requested_kelvin
        )

    @property
    def hs_color(self):
        """Return hs color."""
        self._sync_control_owner()
        if self._color_before_request is not None:
            hs, kelvin = self._confirmed_colors()
            if hs is not None or kelvin is not None:
                return hs
            return self._requested_hs
        hs, kelvin = self._observed_color_readback()
        if hs is not None or kelvin is not None:
            return hs
        return (
            self._observed_hs if self._observed_hs is not None else self._requested_hs
        )

    @property
    def assumed_state(self) -> bool:
        """Return whether state is assumed."""
        last_refresh_success = (
            self.coordinator.data and self.alexa_entity_id in self.coordinator.data
        )
        return not last_refresh_success

    async def _set_state(self, power_on, brightness=None, kelvin=None, hs_color=None):
        # Serialize construction, dispatch and acceptance for this light only.
        # Exit the lock before awaiting any confirmation refresh.
        async with AsyncExitStack() as confirmation, self._command_lock:
            await self._write_state(
                power_on, brightness, kelvin, hs_color, confirmation
            )

    async def _write_state(self, power_on, brightness, kelvin, hs_color, confirmation):
        # This is "rounding" on kelvin to the closest value Alexa is willing to acknowledge the existence of.
        # The alternative implementation would be to use effects instead.
        # That is far more non-standard, and would lock users out of things like the Flux integration.
        # The downsides to this approach is that the UI is giving the user a slider
        # When the user picks a slider value, the UI will "jump" to the closest possible value.
        # This trade-off doesn't feel as bad in practice as it sounds.
        adjusted_kelvin, color_temperature_name = kelvin_to_alexa(kelvin)
        if color_temperature_name is None:
            # This is "rounding" on HS color to closest value Alexa supports.
            # The alexa color list is short, but covers a pretty broad spectrum.
            # Like for kelvin above, this sounds bad but works ok in practice.
            adjusted_hs, color_name = hs_to_alexa_color(hs_color)
        else:
            # If a color temperature is being set, it is not possible to also adjust the color.
            adjusted_hs = None
            color_name = None

        self._sync_control_owner()
        brightness_before = tuple(
            sample for sample, _ in self._brightness_observations()
        )
        dispatch_started = monotonic()

        def record_accepted_state(
            requested_at: datetime.datetime, color_before=None, transmitted_level=None
        ) -> None:
            self._requested_power = power_on
            if brightness is not None or transmitted_level is not None:
                self._observed_brightness = None
                self._requested_ha_brightness = (
                    brightness
                    if brightness is not None
                    else round(transmitted_level * 255)
                )
                self._requested_brightness_at = requested_at
                self._brightness_before_request = brightness_before
                self._brightness_requested_monotonic = dispatch_started
                self._color_brightness = (
                    brightness / 255 if brightness is not None else transmitted_level
                )
                self._accepted_color_brightness = self._color_brightness
                self._color_brightness_observation = None
            elif _sample_after_request(
                dedicated := self._brightness_sample(),
                self._requested_brightness_at,
                next(
                    (
                        prior
                        for prior in self._brightness_before_request
                        if prior is dedicated
                    ),
                    None,
                ),
            ):
                self._observed_brightness = self.brightness
            if adjusted_kelvin is not None:
                # Clear HS so Home Assistant reports the color temperature mode.
                self._requested_kelvin = adjusted_kelvin
                self._requested_hs = None
            elif adjusted_hs is not None:
                self._requested_kelvin = self.color_temp_kelvin
                self._requested_hs = adjusted_hs
            if adjusted_kelvin is not None or adjusted_hs is not None:
                self._requested_color_at = requested_at
                self._observed_kelvin = None
                self._observed_hs = None
                self._color_before_request = color_before
                self._color_requested_monotonic = (
                    dispatch_started if color_before is not None else None
                )
            elif self._color_before_request is None:
                hs_sample, temperature_sample = self._color_samples()
                if _sample_after_request(hs_sample, self._requested_color_at, None):
                    self._observed_hs = self.hs_color
                if _sample_after_request(
                    temperature_sample, self._requested_color_at, None
                ):
                    self._observed_kelvin = self.color_temp_kelvin
            self._requested_state_at = requested_at
            self.schedule_update_ha_state()

        if callable(getattr(AlexaAPI, "set_light_state_gql", None)):
            percent = ha_brightness_to_alexa(brightness)
            color = None
            if adjusted_hs is not None:
                level = brightness / 255 if brightness is not None else None
                if level is None:
                    _, level = self._color_brightness_sample()
                color = (adjusted_hs[0], adjusted_hs[1] / 100, level)
            color_before = self._color_samples()
            # A coordinator poll may collect a newer sample during the write.
            requested_at = datetime.datetime.now(datetime.timezone.utc)

            if await async_control_gql(
                self,
                power_on,
                on_accepted=lambda: record_accepted_state(
                    requested_at, color_before, color[2] if color is not None else None
                ),
                confirmation=confirmation,
                brightness=round(percent) if percent is not None else None,
                color=color,
                color_temperature=(
                    round(adjusted_kelvin) if adjusted_kelvin is not None else None
                ),
            ):
                return

        dispatched_owner = control_owner(self)
        response = await AlexaAPI.set_light_state(
            self._login,
            self.alexa_entity_id,
            power_on,
            brightness=ha_brightness_to_alexa(brightness),
            color_temperature_name=color_temperature_name,
            color_name=color_name,
        )
        if control_refused(response):
            confirmation.push_async_exit(partial(refresh_after_refusal, self))
            raise HomeAssistantError(
                f"Alexa did not accept the light command for {self._name}"
            )
        verify_legacy_control_owner(self, dispatched_owner, confirmation)
        record_accepted_state(datetime.datetime.now(datetime.timezone.utc))

        # Confirm quickly, but debounce to avoid spamming during slider drags.
        account = get_account_or_none(
            self.hass, self._login.email, getattr(self._login, "url", None)
        )
        if account:
            debouncer = account.get("confirm_refresh_debouncer")
            if debouncer:
                confirmation.push_async_callback(debouncer.async_call)

    async def async_turn_on(self, **kwargs):
        """Turn on."""
        brightness = None
        kelvin = None
        hs_color = None
        if (
            ColorMode.ONOFF not in self._attr_supported_color_modes
            and ATTR_BRIGHTNESS in kwargs
        ):
            brightness = kwargs[ATTR_BRIGHTNESS]
        if (
            ColorMode.COLOR_TEMP in self._attr_supported_color_modes
            and ATTR_COLOR_TEMP_KELVIN in kwargs
        ):
            kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
        if ColorMode.HS in self._attr_supported_color_modes and ATTR_HS_COLOR in kwargs:
            hs_color = kwargs[ATTR_HS_COLOR]
        await self._set_state(True, brightness, kelvin, hs_color)

    async def async_turn_off(self, **kwargs):  # pylint:disable=unused-argument
        """Turn off."""
        await self._set_state(False)


def kelvin_to_alexa(kelvin: Optional[float]) -> tuple[Optional[float], Optional[str]]:
    """Convert a given color temperature in kelvin to the closest available value that Alexa has support for."""
    if kelvin is None:
        return None, None
    if kelvin <= 2400:
        return 2200, "warm_white"
    if kelvin <= 3200:
        return 2700, "soft_white"
    if kelvin <= 4400:
        return 4000, "white"
    if kelvin <= 6000:
        return 5400, "daylight_white"
    return 6500, "cool_white"


def ha_brightness_to_alexa(ha_brightness: Optional[float]) -> Optional[float]:
    """Convert HA brightness to alexa brightness."""
    return (ha_brightness / 255 * 100) if ha_brightness is not None else None


def alexa_brightness_to_ha(alexa: Optional[float]) -> Optional[int]:
    """Convert Alexa brightness to HA brightness."""
    return round(alexa / 100 * 255) if valid_alexa_brightness(alexa) else None


# This is a fairly complete list of all the colors that Alexa will respond to and their associated RGB value.
ALEXA_COLORS = {
    "alice_blue": (240, 248, 255),
    "antique_white": (250, 235, 215),
    "aqua": (0, 255, 255),
    "aquamarine": (127, 255, 212),
    "azure": (240, 255, 255),
    "beige": (245, 245, 220),
    "bisque": (255, 228, 196),
    "black": (0, 0, 0),
    "blanched_almond": (255, 235, 205),
    "blue": (0, 0, 255),
    "blue_violet": (138, 43, 226),
    "brown": (165, 42, 42),
    "burlywood": (222, 184, 135),
    "cadet_blue": (95, 158, 160),
    "chartreuse": (127, 255, 0),
    "chocolate": (210, 105, 30),
    "coral": (255, 127, 80),
    "cornflower_blue": (100, 149, 237),
    "cornsilk": (255, 248, 220),
    "crimson": (220, 20, 60),
    "cyan": (0, 255, 255),
    "dark_blue": (0, 0, 139),
    "dark_cyan": (0, 139, 139),
    "dark_goldenrod": (184, 134, 11),
    "dark_green": (0, 100, 0),
    "dark_grey": (169, 169, 169),
    "dark_khaki": (189, 183, 107),
    "dark_magenta": (139, 0, 139),
    "dark_olive_green": (85, 107, 47),
    "dark_orange": (255, 140, 0),
    "dark_orchid": (153, 50, 204),
    "dark_red": (139, 0, 0),
    "dark_salmon": (233, 150, 122),
    "dark_sea_green": (143, 188, 143),
    "dark_slate_blue": (72, 61, 139),
    "dark_slate_grey": (47, 79, 79),
    "dark_turquoise": (0, 206, 209),
    "dark_violet": (148, 0, 211),
    "deep_pink": (255, 20, 147),
    "deep_sky_blue": (0, 191, 255),
    "dim_grey": (105, 105, 105),
    "dodger_blue": (30, 144, 255),
    "firebrick": (178, 34, 34),
    "floral_white": (255, 250, 240),
    "forest_green": (34, 139, 34),
    "fuchsia": (255, 0, 255),
    "gainsboro": (220, 220, 220),
    "ghost_white": (248, 248, 255),
    "gold": (255, 215, 0),
    "goldenrod": (218, 165, 32),
    "green": (0, 128, 0),
    "green_yellow": (173, 255, 47),
    "grey": (128, 128, 128),
    "honey_dew": (240, 255, 240),
    "hot_pink": (255, 105, 180),
    "indian_red": (205, 92, 92),
    "indigo": (75, 0, 130),
    "ivory": (255, 255, 240),
    "khaki": (240, 230, 140),
    "lavender": (230, 230, 250),
    "lavender_blush": (255, 240, 245),
    "lawn_green": (124, 252, 0),
    "lemon_chiffon": (255, 250, 205),
    "light_blue": (173, 216, 230),
    "light_coral": (240, 128, 128),
    "light_cyan": (224, 255, 255),
    "light_goldenrod_yellow": (250, 250, 210),
    "light_green": (144, 238, 144),
    "light_grey": (211, 211, 211),
    "light_pink": (255, 182, 193),
    "light_salmon": (255, 160, 122),
    "light_sea_green": (32, 178, 170),
    "light_sky_blue": (135, 206, 250),
    "light_slate_grey": (119, 136, 153),
    "light_steel_blue": (176, 196, 222),
    "light_yellow": (255, 255, 224),
    "lime": (0, 255, 0),
    "lime_green": (50, 205, 50),
    "linen": (250, 240, 230),
    "magenta": (255, 0, 255),
    "maroon": (128, 0, 0),
    "medium_aqua_marine": (102, 205, 170),
    "medium_blue": (0, 0, 205),
    "medium_orchid": (186, 85, 211),
    "medium_purple": (147, 112, 219),
    "medium_sea_green": (60, 179, 113),
    "medium_slate_blue": (123, 104, 238),
    "medium_spring_green": (0, 250, 154),
    "medium_turquoise": (72, 209, 204),
    "medium_violet_red": (199, 21, 133),
    "midnight_blue": (25, 25, 112),
    "mint_cream": (245, 255, 250),
    "misty_rose": (255, 228, 225),
    "moccasin": (255, 228, 181),
    "navajo_white": (255, 222, 173),
    "navy": (0, 0, 128),
    "old_lace": (253, 245, 230),
    "olive": (128, 128, 0),
    "olive_drab": (107, 142, 35),
    "orange": (255, 165, 0),
    "orange_red": (255, 69, 0),
    "orchid": (218, 112, 214),
    "pale_goldenrod": (238, 232, 170),
    "pale_green": (152, 251, 152),
    "pale_turquoise": (175, 238, 238),
    "pale_violet_red": (219, 112, 147),
    "papaya_whip": (255, 239, 213),
    "peach_puff": (255, 218, 185),
    "peru": (205, 133, 63),
    "pink": (255, 192, 203),
    "plum": (221, 160, 221),
    "powder_blue": (176, 224, 230),
    "purple": (128, 0, 128),
    "rebecca_purple": (102, 51, 153),
    "red": (255, 0, 0),
    "rosy_brown": (188, 143, 143),
    "royal_blue": (65, 105, 225),
    "saddle_brown": (139, 69, 19),
    "salmon": (250, 128, 114),
    "sandy_brown": (244, 164, 96),
    "sea_green": (46, 139, 87),
    "sea_shell": (255, 245, 238),
    "sienna": (160, 82, 45),
    "silver": (192, 192, 192),
    "sky_blue": (135, 206, 235),
    "slate_blue": (106, 90, 205),
    "slate_grey": (112, 128, 144),
    "snow": (255, 250, 250),
    "spring_green": (0, 255, 127),
    "steel_blue": (70, 130, 180),
    "tan": (210, 180, 140),
    "teal": (0, 128, 128),
    "thistle": (216, 191, 216),
    "tomato": (255, 99, 71),
    "turquoise": (64, 224, 208),
    "violet": (238, 130, 238),
    "wheat": (245, 222, 179),
    "white": (255, 255, 255),
    "white_smoke": (245, 245, 245),
    "yellow": (255, 255, 0),
    "yellow_green": (154, 205, 50),
}


def red_mean(color1: tuple[int, int, int], color2: tuple[int, int, int]) -> float:
    """Get an approximate 'distance' between two colors using red mean.

    Wikipedia says this method is "one of the better low-cost approximations".
    """
    r_avg = (color2[0] + color1[0]) / 2
    r_delta = color2[0] - color1[0]
    g_delta = color2[1] - color1[1]
    b_delta = color2[2] - color1[2]
    r_term = (2 + r_avg / 256) * pow(r_delta, 2)
    g_term = 4 * pow(g_delta, 2)
    b_term = (2 + (255 - r_avg) / 256) * pow(b_delta, 2)
    return sqrt(r_term + g_term + b_term)


def alexa_color_name_to_rgb(color_name: str) -> tuple[int, int, int]:
    """Convert an alexa color name into RGB."""
    return color_name_to_rgb(color_name.replace("_", ""))


def rgb_to_alexa_color(
    rgb: tuple[int, int, int],
) -> tuple[Optional[tuple[float, float]], Optional[str]]:
    """Convert a given RGB value into the closest Alexa color."""
    name, alexa_rgb = min(
        ALEXA_COLORS.items(),
        key=lambda alexa_color: red_mean(alexa_color[1], rgb),
    )
    red, green, blue = alexa_rgb
    return color_RGB_to_hs(red, green, blue), name


def hs_to_alexa_color(
    hs_color: Optional[tuple[float, float]],
) -> tuple[Optional[tuple[float, float]], Optional[str]]:
    """Convert a given hue/saturation value into the closest Alexa color."""
    if hs_color is None:
        return None, None
    hue, saturation = hs_color
    return rgb_to_alexa_color(color_hs_to_RGB(hue, saturation))


def hsb_to_alexa_color(
    hsb: Optional[tuple[float, float, float]],
) -> tuple[Optional[tuple[float, float]], Optional[str]]:
    """Convert a given hue/saturation/brightness value into the closest Alexa color."""
    if hsb is None:
        return None, None
    hue, saturation, brightness = hsb
    return rgb_to_alexa_color(color_hsb_to_RGB(hue, saturation, brightness))
