"""
Alexa Devices Sensors.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

from dataclasses import dataclass
import datetime
import logging
import math
from time import monotonic
from typing import Callable, ClassVar, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    CONF_URL,
    PERCENTAGE,
    UnitOfTemperature,
    __version__ as HA_VERSION,
)
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady, NoEntitySpecifiedError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt
from packaging import version

from . import (
    CONF_EMAIL,
    CONF_EXCLUDE_DEVICES,
    CONF_INCLUDE_DEVICES,
    DOMAIN as ALEXA_DOMAIN,
    account_device_identifier,
    hide_email,
    hide_serial,
)
from .account_auth import subscribe_authentication
from .alexa_entity import (
    parse_air_quality_from_coordinator,
    parse_temperature_from_coordinator,
    parse_value_from_coordinator,
)
from .const import (
    ALEXA_AIR_QUALITY_DEVICE_CLASS,
    ALEXA_ICON_CONVERSION,
    ALEXA_ICON_DEFAULT,
    ALEXA_UNIT_CONVERSION,
    CONF_DEBUG,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    EPOCH_MS_THRESHOLD,
    RECURRING_DAY,
    RECURRING_PATTERN,
    RECURRING_PATTERN_ISO_SET,
)
from .helpers import (
    add_devices,
    alarm_just_dismissed,
    config_entry_config,
    get_account,
    get_account_for_entry_or_email,
    is_http2_enabled,
    safe_get,
)
from .services import alarm_days

_LOGGER = logging.getLogger(__name__)

LOCAL_TIMEZONE = datetime.datetime.now(datetime.timezone.utc).astimezone().tzinfo

_ABSOLUTE_ZERO = {"CELSIUS": -273.15, "FAHRENHEIT": -459.67, "KELVIN": 0}

# Fired timer runs are remembered after Amazon stops reporting the timer, so
# keep only the most recent ones.
_MAX_FIRED_TIMER_RUNS = 50
_MAX_CANCELLED_TIMER_IDENTITIES = 200
_TIMER_CANCELLATION_RECONCILE_TIMEOUT = 60


@dataclass
class _PendingTimerCancellation:
    """One timer deletion awaiting Amazon's response."""

    timer: dict
    item_key: object | None = None
    due: tuple | None = None
    removed: bool = False
    detached: bool = False
    reconcile_after: float | None = None
    cancel_reconciliation: Callable[[], None] | None = None

    def stop_reconciliation(self) -> None:
        """Disarm a pending reconciliation timeout."""
        cancel, self.cancel_reconciliation = self.cancel_reconciliation, None
        self.reconcile_after = None
        if cancel is not None:
            cancel()


async def async_setup_platform(hass, config, add_devices_callback, discovery_info=None):
    # pylint: disable=too-many-locals
    """Set up the Alexa sensor platform."""
    devices: list[AlexaMediaNotificationSensor] = []
    SENSOR_TYPES = {  # pylint: disable=invalid-name
        "Alarm": AlarmSensor,
        "Timer": TimerSensor,
        "Reminder": ReminderSensor,
    }
    account = None
    if config:
        account = config.get(CONF_EMAIL)
    if account is None and discovery_info:
        account = safe_get(discovery_info, ["config", CONF_EMAIL])
    if account is None:
        raise ConfigEntryNotReady
    include_filter = config.get(CONF_INCLUDE_DEVICES, [])
    exclude_filter = config.get(CONF_EXCLUDE_DEVICES, [])
    debug = bool(config.get(CONF_DEBUG, False))
    account_url = (config or {}).get(CONF_URL)
    if not account_url and discovery_info:
        account_url = safe_get(discovery_info, ["config", CONF_URL])
    account_dict = get_account(hass, account, account_url)
    _LOGGER.debug("%s: Loading sensors", hide_email(account))
    if "sensor" not in account_dict["entities"]:
        get_account(hass, account, account_url)["entities"]["sensor"] = {}
    for key, device in account_dict["devices"]["media_player"].items():
        if key not in account_dict["entities"]["media_player"]:
            _LOGGER.debug(
                "%s: Media player %s not loaded yet; delaying load",
                hide_email(account),
                hide_serial(key),
            )
            raise ConfigEntryNotReady
        if key not in (account_dict["entities"]["sensor"]):
            account_dict["entities"]["sensor"][key] = {}
            for n_type, class_ in SENSOR_TYPES.items():
                notifications = account_dict.get("notifications") or {}
                key_notifications = notifications.get(key, {})
                n_type_dict = key_notifications.get(n_type, {})
                if (
                    n_type in ("Alarm", "Timer")
                    and "TIMERS_AND_ALARMS" in device["capabilities"]
                ):
                    alexa_client = class_(
                        account_dict["entities"]["media_player"][key],
                        n_type_dict,
                        account,
                        debug=debug,
                    )
                elif n_type in ("Reminder") and "REMINDERS" in device["capabilities"]:
                    alexa_client = class_(
                        account_dict["entities"]["media_player"][key],
                        n_type_dict,
                        account,
                        debug=debug,
                    )
                else:
                    continue
                _LOGGER.debug(
                    "%s: Found %s %s sensor (%s) with next: %s",
                    hide_email(account),
                    hide_serial(key),
                    n_type,
                    len(n_type_dict.keys()),
                    alexa_client.state,
                )
                devices.append(alexa_client)
                account_dict["entities"]["sensor"][key][n_type] = alexa_client
        else:
            for alexa_client in account_dict["entities"]["sensor"][key].values():
                _LOGGER.debug(
                    "%s: Skipping already added device: %s",
                    hide_email(account),
                    alexa_client,
                )

    temperature_sensors = []
    temperature_entities = safe_get(account_dict, ["devices", "temperature"], [])
    if temperature_entities:
        temperature_sensors = await create_temperature_sensors(
            account_dict, temperature_entities, debug=debug
        )

    # AQM Sensors
    air_quality_sensors = []
    aiaqm_entities = safe_get(account_dict, ["devices", "aiaqm"], [])
    if aiaqm_entities:
        air_quality_sensors = await create_air_quality_sensors(
            account_dict, aiaqm_entities, debug=debug
        )

    # Battery sensors for contact sensors discovered through Alexa.
    battery_sensors = []
    binary_entities = safe_get(account_dict, ["devices", "binary_sensor"], [])
    if binary_entities and account_dict["options"].get(CONF_EXTENDED_ENTITY_DISCOVERY):
        battery_sensors = create_battery_sensors(account_dict, binary_entities)

    return await add_devices(
        hide_email(account),
        devices + temperature_sensors + air_quality_sensors + battery_sensors,
        add_devices_callback,
        include_filter,
        exclude_filter,
    )


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Set up Echo sensors and the account authentication diagnostic."""
    result = await async_setup_platform(
        hass, config_entry_config(config_entry), async_add_devices, discovery_info=None
    )
    if not result:
        return False
    account = get_account_for_entry_or_email(hass, config_entry)
    account["sensor_add_devices"] = async_add_devices
    if not account.get("account_sensor_forwarded"):
        async_add_devices([AlexaAccountAuthenticationSensor(account, config_entry)])
        account["account_sensor_forwarded"] = True
    return True


async def async_unload_entry(hass, entry) -> bool:
    """Unload a config entry."""
    account_dict = get_account_for_entry_or_email(hass, entry)
    _LOGGER.debug("Attempting to unload sensors")

    for key, sensors in list(account_dict["entities"]["sensor"].items()):
        for sensor_key, device in list(sensors.items()):
            if isinstance(device, dict):
                # Air_Quality stores sensors in a nested dict
                for nested_key, nested_sensor in list(device.items()):
                    _LOGGER.debug("Removing %s", nested_sensor)
                    await nested_sensor.async_remove()
                    device.pop(nested_key, None)
                sensors.pop(sensor_key, None)
                continue

            _LOGGER.debug("Removing %s", device)
            await device.async_remove()
            sensors.pop(sensor_key, None)

        if not sensors:
            account_dict["entities"]["sensor"].pop(key, None)

    return True


async def create_temperature_sensors(
    account_dict,
    temperature_entities,
    debug: bool = False,
):
    """Create temperature sensors."""
    devices = []
    coordinator = account_dict["coordinator"]

    for temp in temperature_entities:
        if debug:
            _LOGGER.debug(
                "Creating entity %s for a temperature sensor with name %s (%s)",
                temp["id"],
                temp["name"],
                temp,
            )

        serial = temp["device_serial"]

        # Temperature can be from an Echo OR from an AIAQM endpoint.
        # If it's AIAQM, attach the sensor to the synthetic AIAQM HA device
        # so all AIAQM entities group under one HA device.
        is_aiaqm = bool(temp.get("is_aiaqm"))
        if is_aiaqm:
            device_ident = (ALEXA_DOMAIN, serial)
            aiaqm_device_serial = serial
        else:
            device_ident = lookup_device_info(account_dict, serial)
            aiaqm_device_serial = None

        sensor = TemperatureSensor(
            coordinator,
            temp["id"],
            temp["name"],
            device_ident,
            device_serial=aiaqm_device_serial,
            debug=debug,
        )

        account_dict["entities"]["sensor"].setdefault(serial, {})
        account_dict["entities"]["sensor"][serial]["Temperature"] = sensor
        devices.append(sensor)

    return devices


async def create_air_quality_sensors(
    account_dict, air_quality_entities, debug: bool = False
):
    devices = []
    coordinator = account_dict["coordinator"]

    for temp in air_quality_entities:
        _LOGGER.debug(
            "Creating sensors for %s id: %s",
            temp["name"],
            temp["id"],
        )
        subsensors = temp.get("sensors")
        if not isinstance(subsensors, list) or not subsensors:
            _LOGGER.debug(
                "Skipping AIAQM %s (%s): no parsed subsensors found",
                temp.get("name"),
                temp.get("id"),
            )
            continue

        last_index = len(subsensors) - 1
        seen_sensor_types: set[str] = set()

        for idx, subsensor in enumerate(subsensors):
            prefix = "└─" if idx == last_index else "├─"
            sensor_type = subsensor.get("sensorType")
            instance = subsensor.get("instance")
            unit = subsensor.get("unit", "")

            if sensor_type in seen_sensor_types:
                _LOGGER.debug(
                    "%sSkipping duplicate AQM sensorType %s (instance=%s)",
                    prefix,
                    sensor_type,
                    instance,
                )
                continue
            if sensor_type:
                seen_sensor_types.add(sensor_type)

            if not sensor_type or instance is None:
                _LOGGER.debug(
                    "%sSkipping AIAQM subsensor missing sensorType/instance: %s",
                    prefix,
                    subsensor,
                )
                continue

            serial = temp.get("device_serial")
            if not serial:
                _LOGGER.debug(
                    "Skipping AIAQM subsensor %s: missing device_serial",
                    temp.get("name"),
                )
                continue
            device_ident = (ALEXA_DOMAIN, serial)
            _LOGGER.debug(
                " %s AQM sensor: %s",
                prefix,
                sensor_type.rsplit(".", 1)[-1],
            )
            sensor = AirQualitySensor(
                coordinator,
                temp["id"],
                temp["name"],
                device_ident,
                sensor_type,
                instance,
                unit,
                device_serial=serial,
                debug=debug,
            )
            account_dict["entities"]["sensor"].setdefault(serial, {})
            account_dict["entities"]["sensor"][serial].setdefault("Air_Quality", {})
            account_dict["entities"]["sensor"][serial]["Air_Quality"][
                sensor.unique_id
            ] = sensor
            devices.append(sensor)
    return devices


def create_battery_sensors(account_dict, binary_entities):
    """Create battery sensors for contact sensors that report a battery level."""
    devices = []
    coordinator = account_dict["coordinator"]

    for entity in binary_entities:
        if not entity.get("battery_level"):
            continue
        sensor = AlexaBatterySensor(coordinator, entity)
        account_dict["entities"]["sensor"].setdefault(entity["id"], {})[
            "Battery"
        ] = sensor
        devices.append(sensor)

    return devices


def lookup_device_info(account_dict, device_serial):
    """Get the device to use for a given Echo based on a given device serial id.

    This may return nothing as there is no guarantee that a given temperature sensor
    is actually attached to an Echo.
    """
    for key, mediaplayer in account_dict["entities"]["media_player"].items():
        if (
            key == device_serial
            and mediaplayer.device_info
            and "identifiers" in mediaplayer.device_info
        ):
            for ident in mediaplayer.device_info["identifiers"]:
                return ident
    return None


class AlexaAccountAuthenticationSensor(SensorEntity):
    """Show the login status on the virtual Alexa Account device."""

    _attr_has_entity_name = True
    _attr_name = "Authentication"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:account-check"
    _attr_should_poll = False

    def __init__(self, account: dict, config_entry) -> None:
        """Bind this diagnostic to the account, not an Echo."""
        self._account = account
        self._attr_unique_id = f"{config_entry.entry_id}_account_authentication"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={account_device_identifier(config_entry)},
        )

    async def async_added_to_hass(self) -> None:
        """React to authentication transitions without coordinator polling."""
        await super().async_added_to_hass()
        self.async_on_remove(
            subscribe_authentication(self._account, self.async_write_ha_state)
        )

    @property
    def available(self) -> bool:
        """Keep the diagnostic visible if Amazon is unavailable."""
        return True

    @property
    def native_value(self) -> str:
        """Return the current login status."""
        login = self._account.get("login_obj")
        return (
            "authenticated"
            if login is not None and login.status.get("login_successful")
            else "not authenticated"
        )


class TemperatureSensor(SensorEntity, CoordinatorEntity):
    """A temperature sensor reported by an Echo or an AIAQM endpoint."""

    _attr_has_entity_name = True
    _attr_translation_key = "temperature"

    def __init__(
        self,
        coordinator,
        entity_id,
        name,
        device_ident,
        *,
        device_serial: Optional[str] = None,
        debug: bool = False,
    ):
        """Initialize temperature sensor."""
        super().__init__(coordinator)
        self._debug = bool(debug)
        self.alexa_entity_id = entity_id
        self._device_name = name
        # Need to append "+temperature" because the Alexa entityId is for a physical device
        # and a single physical device can have multiple HA entities
        self._attr_unique_id = entity_id + "_temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        value_and_scale: Optional[dict] = parse_temperature_from_coordinator(
            coordinator, entity_id, debug=self._debug
        )
        self._attr_native_value = self._get_temperature_value(value_and_scale)
        self._attr_native_unit_of_measurement = self._get_temperature_scale(
            value_and_scale
        )

        # Attach to an HA device by identifier:
        # - Echo: (DOMAIN, serial)
        # - AIAQM: (DOMAIN, <hardware serial>)
        if device_ident:
            # If we were given an AIAQM serial, expose richer device info in HA.
            if device_serial:
                self._attr_device_info = dr.DeviceInfo(
                    identifiers={device_ident},
                    serial_number=device_serial,
                    manufacturer="Amazon",
                    model="Indoor Air Quality Monitor",
                    name=name,
                )
            else:
                # Echo-attached temp: just bind to the existing HA device by identifier.
                self._attr_device_info = dr.DeviceInfo(
                    identifiers={device_ident},
                )
        else:
            self._attr_device_info = None

        _LOGGER.debug("Coordinator init: %s Temperature", self._device_name)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        value_and_scale = parse_temperature_from_coordinator(
            self.coordinator, self.alexa_entity_id, debug=self._debug
        )
        self._attr_native_value = self._get_temperature_value(value_and_scale)
        self._attr_native_unit_of_measurement = self._get_temperature_scale(
            value_and_scale
        )
        value_str = (
            self._attr_native_value if self._attr_native_value is not None else ""
        )
        unit_str = self._attr_native_unit_of_measurement or ""
        _LOGGER.debug(
            "Coordinator update: %s Temperature: %s%s",
            self._device_name,
            value_str,
            unit_str,
        )
        super()._handle_coordinator_update()

    def _get_temperature_value(self, value):
        if not value or "value" not in value:
            return None
        raw = value.get("value")
        if getattr(self, "_debug", False):
            _LOGGER.debug("TemperatureSensor value: %s", raw)
        scale = value.get("scale")
        floor = _ABSOLUTE_ZERO.get(scale) if isinstance(scale, str) else None
        try:
            below_floor = floor is not None and float(raw) < floor
        except (TypeError, ValueError):
            below_floor = False
        if below_floor:
            _LOGGER.debug(
                "%s: ignoring impossible temperature %s %s",
                self._device_name,
                raw,
                scale,
            )
            return None
        return raw

    def _get_temperature_scale(self, value):
        if value and "scale" in value:
            if getattr(self, "_debug", False):
                _LOGGER.debug("TemperatureSensor scale: %s", value.get("scale"))
            if value.get("scale") == "CELSIUS":
                return UnitOfTemperature.CELSIUS
            if value.get("scale") == "FAHRENHEIT":
                return UnitOfTemperature.FAHRENHEIT
            if value.get("scale") == "KELVIN":
                return UnitOfTemperature.KELVIN
        return None


# Mapping from Alexa AirQuality sensor types to translation keys
AIR_QUALITY_TRANSLATION_KEYS = {
    "Alexa.AirQuality.CarbonMonoxide": "air_quality_carbon_monoxide",
    "Alexa.AirQuality.Humidity": "air_quality_humidity",
    "Alexa.AirQuality.IndoorAirQuality": "air_quality_indoor_air_quality",
    "Alexa.AirQuality.ParticulateMatter": "air_quality_particulate_matter",
    "Alexa.AirQuality.VolatileOrganicCompounds": "air_quality_volatile_organic_compounds",
}


class AirQualitySensor(SensorEntity, CoordinatorEntity):
    """An air quality sensor reported by an Amazon indoor air quality monitor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator,
        entity_id,
        name,
        device_ident,
        sensor_name,
        instance,
        unit,
        *,
        device_serial: Optional[str] = None,
        debug: bool = False,
    ):
        super().__init__(coordinator)
        self._debug = bool(debug)
        self.alexa_entity_id = entity_id
        self._device_name = name
        self._sensor_type = sensor_name
        # Set translation key based on sensor type
        self._attr_translation_key = AIR_QUALITY_TRANSLATION_KEYS.get(
            sensor_name, "air_quality"
        )
        if sensor_name == "Alexa.AirQuality.ParticulateMatterPM10":
            self._attr_translation_key = None
            self._attr_name = "PM10"
        # tidy up name for unique_id and logging
        self._sensor_name = sensor_name.replace("Alexa.AirQuality.", "")
        self._sensor_name = "".join(
            " " + char if char.isupper() else char.strip() for char in self._sensor_name
        ).strip()
        self._attr_device_class = ALEXA_AIR_QUALITY_DEVICE_CLASS.get(sensor_name)
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_value: Optional[int | float | str] = (
            parse_air_quality_from_coordinator(
                coordinator, entity_id, instance, debug=self._debug
            )
        )
        self._attr_native_unit_of_measurement: Optional[str] = (
            ALEXA_UNIT_CONVERSION.get(unit)
        )
        if sensor_name == "Alexa.AirQuality.ParticulateMatterPM10":
            # CamelCase splitting would yield "particulate_matter_p_m10"
            unique_suffix = "pm10"
        else:
            unique_suffix = self._sensor_name.replace(" ", "_").lower()
        self._attr_unique_id = f"{entity_id}_{unique_suffix}"
        self._attr_icon = ALEXA_ICON_CONVERSION.get(sensor_name, ALEXA_ICON_DEFAULT)

        # Attach to the synthetic AIAQM device so all AQM sensors group under one device.
        if device_ident:
            if device_serial:
                self._attr_device_info = dr.DeviceInfo(
                    identifiers={device_ident},
                    serial_number=device_serial,
                    manufacturer="Amazon",
                    model="Indoor Air Quality Monitor",
                    name=name,
                )
            else:
                self._attr_device_info = dr.DeviceInfo(
                    identifiers={device_ident},
                )
        else:
            self._attr_device_info = None

        self._instance = instance
        _LOGGER.debug("Coordinator init: %s %s", self._device_name, self._sensor_name)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_native_value = parse_air_quality_from_coordinator(
            self.coordinator, self.alexa_entity_id, self._instance, debug=self._debug
        )
        value_str = (
            self._attr_native_value if self._attr_native_value is not None else ""
        )
        unit_str = self._attr_native_unit_of_measurement or ""
        fmt = (
            "Coordinator update: %s %s: %s%s"
            if unit_str in ("", "%")
            else "Coordinator update: %s %s: %s %s"
        )
        _LOGGER.debug(
            fmt,
            self._device_name,
            self._sensor_name,
            value_str,
            unit_str,
        )
        super()._handle_coordinator_update()


class AlexaBatterySensor(SensorEntity, CoordinatorEntity):
    """Battery level of a contact sensor discovered through Alexa."""

    _attr_has_entity_name = True
    _attr_translation_key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator, details):
        """Initialize the battery sensor."""
        super().__init__(coordinator)
        self.alexa_entity_id = details["id"]
        self._name = details["name"]
        self._attr_unique_id = f"{self.alexa_entity_id}_battery"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(ALEXA_DOMAIN, self.alexa_entity_id)},
            name=self._name,
        )
        self._update_value()

    def _update_value(self):
        """Read the battery level from the coordinator."""
        self._attr_native_value = parse_value_from_coordinator(
            self.coordinator,
            self.alexa_entity_id,
            "Alexa.BatteryLevelSensor",
            "batteryLevel",
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_value()
        super()._handle_coordinator_update()


class AlexaMediaNotificationSensor(SensorEntity):
    """Representation of Alexa Media sensors."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = None
    _unrecorded_attributes = frozenset({"brief", "sorted_active", "sorted_all"})

    # Guard for internal HA API - only override if base class has this property
    if hasattr(SensorEntity, "_unit_of_measurement_translation_key"):

        @property
        def _unit_of_measurement_translation_key(self) -> str | None:
            """Return None to prevent unit translation lookup before platform registration.

            This override is necessary because HA tries to resolve unit translation
            when translation_key is set, but platform_data is None before entity
            registration. Timestamp sensors have no units, so we can safely return None.
            """
            return None

    _LABEL_KEY_MAP: ClassVar[dict[str, str]] = {
        "Alarm": "alarmLabel",
        "Timer": "timerLabel",
        "Reminder": "reminderLabel",
    }

    def __init__(
        self,
        client,
        n_dict,
        sensor_property: str,
        account,
        name="Next Notification",
        icon=None,
        debug: bool = False,
    ):
        """Initialize the Alexa sensor device."""
        # Class info
        self._debug = bool(debug)
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_state_class = None
        self._attr_native_value: Optional[datetime.datetime] = None
        self._attr_unique_id = f"{client.unique_id}_{name}"
        self._attr_icon = icon
        self._attr_device_info = {
            "identifiers": {(ALEXA_DOMAIN, client.unique_id)},
        }
        self._attr_assumed_state = client.assumed_state
        self._client = client
        self._n_dict = n_dict
        self._sensor_property = sensor_property
        self._account = account
        self._type = "" if not self._type else self._type
        self._all = []
        self._active = []
        self._next: Optional[dict] = None
        self._prior_value = None
        self._timestamp: Optional[datetime.datetime] = None
        self._tracker: Optional[Callable] = None
        self._expired_trackers: dict[str, Callable] = {}
        self._deadline_retained_timers: dict[str, str | None] = {}
        self._cleanup_retained_timers: set[str] = set()
        self._expired_timer_versions: dict[str, str | None] = {}
        self._expired_timer_records: dict[str, tuple[object, dict]] = {}
        # Remember completed versioned runs even if callbacks fire out of order.
        self._fired_timer_runs: dict[tuple[str, str], None] = {}
        self._cancelled_timer_runs: dict[
            tuple[object, str | None], dict[object, None]
        ] = {}
        self._pending_timer_cancellations: dict[
            tuple[str, str | None], _PendingTimerCancellation
        ] = {}
        self._running_timer_runs: dict[str, str] = {}
        self._prior_amz_id: Optional[str] = None
        self._dismissed: Optional[datetime.datetime] = None
        self._status: Optional[str] = None
        self._amz_id: Optional[str] = None
        self._version: Optional[str] = None
        self._next_item_key: object | None = None

    def _coerce_datetime(self, value) -> Optional[datetime.datetime]:
        """Best-effort conversion of Alexa datetime-ish values to aware datetime."""

        def _ensure_aware(parsed: datetime.datetime) -> datetime.datetime:
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                return parsed
            timezone = dt.get_time_zone(
                self._client._timezone  # pylint: disable=protected-access
            )
            return parsed.replace(tzinfo=timezone or LOCAL_TIMEZONE)

        if isinstance(value, datetime.datetime):
            return _ensure_aware(value)

        if value in (None, ""):
            return None

        if isinstance(value, (int, float)):
            ts = value / 1000 if value > EPOCH_MS_THRESHOLD else value
            return datetime.datetime.fromtimestamp(ts, tz=LOCAL_TIMEZONE)

        if isinstance(value, str):
            parsed = dt.parse_datetime(value)
            if parsed is None:
                return None
            return _ensure_aware(parsed)

        return None

    def _normalize_alarm_snooze_state(self, value):
        """Normalize snoozed alarm state before sorting/selecting next.

        Amazon can report a snoozed alarm without a reliable future
        ``snoozedToTime``. In that case, do not synthesize ``snoozedToTime``
        from the original alarm time; that value can be stale or already
        expired. Keep the alarm status as SNOOZED and let active filtering
        preserve it.
        """
        if self._type != "Alarm" or not value:
            return value

        next_item = value[1]
        if not isinstance(next_item, dict):
            return value

        if next_item.get("status") != "SNOOZED":
            return value

        snoozed_to = self._coerce_datetime(next_item.get("snoozedToTime"))
        now = dt.now()

        if snoozed_to and snoozed_to > now:
            next_item["snoozedToTime"] = snoozed_to
            next_item[self._sensor_property] = snoozed_to
            return value

        # Missing or expired snoozedToTime should not make a SNOOZED alarm
        # inactive. Drop the unusable snooze timestamp so the status remains the
        # source of truth, matching the pre-5.15.1 behavior more closely.
        next_item["snoozedToTime"] = None
        return value

    def _is_active_notification(self, item, _now):
        """Return whether a notification should be considered active."""
        status = item[1].get("status")
        if status == "ON":
            return True

        # Treat SNOOZED as active even when Amazon omits or returns an expired
        # snoozedToTime. The notification status is more reliable than the
        # derived timestamp in current Alexa payloads.
        if status == "SNOOZED":
            return True

        return False

    def _select_next_alarm(self, now):
        """Select next alarm, preferring future active alarms over skipped past ones."""
        future_active = []
        skipped_past = []

        for item in self._active:
            when = self._coerce_datetime(item[1].get(self._sensor_property))
            if when is not None and when > now:
                future_active.append(item)
            else:
                skipped_past.append((item, when))

        if self._debug and skipped_past:
            summary = [
                {
                    "id": v.get("id"),
                    "status": v.get("status"),
                    self._sensor_property: when,
                    "snoozedToTime": v.get("snoozedToTime"),
                }
                for (_, v), when in skipped_past
            ]

            _LOGGER.debug(
                "%s: %s %s skipped past notifications: %s",
                hide_email(self._account),
                hide_serial(self._client.device_serial_number),
                self._type,
                summary,
            )

        return (
            future_active[0][1]
            if future_active
            else (self._active[0][1] if self._active else None)
        )

    def _select_next_timer(self):
        """Select the next timer that still has time left."""
        # Amazon keeps a finished timer as ON with no time remaining, which
        # would otherwise sort ahead of every running timer.
        return next(
            (
                item[1]
                for item in self._active
                if (item[1].get(self._sensor_property) or 0) > 0
            ),
            None,
        )

    def _timer_at_zero(self, timer_id):
        """Return the active zero-time record for a timer id, if any."""
        if self._type != "Timer" or timer_id is None:
            return None
        return next(
            (
                item[1]
                for item in self._active
                if item[1].get("id") == timer_id
                and (item[1].get(self._sensor_property) or 0) <= 0
            ),
            None,
        )

    def _timer_ran_out(self, timer) -> bool:
        """Return whether the given timer is still ON with no time left."""
        # Without an id the record cannot be matched to the same timer.
        if self._type != "Timer" or not timer or timer.get("id") is None:
            return False
        return self._timer_at_zero(timer.get("id")) is not None

    def _keep_expired_timer_event(
        self,
        timer_id,
        *,
        deadline_retained=False,
        version=None,
        timer,
        item_key=None,
    ) -> None:
        """Move the pending event of a timer that reached zero out of _tracker."""
        # Keep the original handle: it holds the deadline that was registered.
        tracker, self._tracker = self._tracker, None
        if cancel := self._expired_trackers.pop(timer_id, None):
            cancel()
        self._cleanup_retained_timers.discard(timer_id)
        self._expired_trackers[timer_id] = tracker
        self._expired_timer_versions[timer_id] = version
        self._expired_timer_records[timer_id] = (item_key, timer.copy())
        if deadline_retained:
            self._deadline_retained_timers[timer_id] = version
        else:
            self._deadline_retained_timers.pop(timer_id, None)

    def _schedule_event(self, event, when) -> None:
        """Fire the event of the given notification at its deadline."""
        timer_id = event[1].get("id")
        if self._type == "Timer" and self._is_timer_cancelled(event[1], event[0]):
            self._tracker = None
            return
        cancelled = False

        @callback
        def _fire(time_date) -> None:
            if cancelled:
                return
            if self._tracker is cancel:
                self._tracker = None
            else:
                self._expired_trackers.pop(timer_id, None)
                self._deadline_retained_timers.pop(timer_id, None)
                self._cleanup_retained_timers.discard(timer_id)
                self._expired_timer_versions.pop(timer_id, None)
                self._expired_timer_records.pop(timer_id, None)
            self._trigger_timer_event(time_date, event)

        unsubscribe = async_track_point_in_utc_time(self.hass, _fire, when)

        def cancel() -> None:
            nonlocal cancelled
            if not cancelled:
                cancelled = True
                unsubscribe()

        self._tracker = cancel

    def _drop_stale_expired_timer_events(self) -> None:
        """Cancel kept events whose timer was removed, stopped or restarted."""
        for timer_id in list(self._expired_trackers):
            retained = timer_id in self._deadline_retained_timers
            pending_version = self._expired_timer_versions.get(timer_id)
            if timer_id in self._cleanup_retained_timers:
                # Cleanup may omit the finished run or report it as stopped.
                # Neither invalidates the known completion of that version.
                reported = next(
                    (timer for _, timer in self._all if timer.get("id") == timer_id),
                    None,
                )
                if reported is None or (
                    reported.get("version") == pending_version
                    and (reported.get(self._sensor_property) or 0) <= 0
                ):
                    continue
            zero_timer = self._timer_at_zero(timer_id)
            if zero_timer is not None:
                self._deadline_retained_timers.pop(timer_id, None)
                if zero_timer.get("version") != pending_version:
                    self._expired_timer_versions.pop(timer_id, None)
                    self._cleanup_retained_timers.discard(timer_id)
                    self._expired_timer_records.pop(timer_id, None)
                    self._expired_trackers.pop(timer_id)()
                continue
            still_omitted = retained and not any(
                item[1].get("id") == timer_id for item in self._all
            )
            if still_omitted:
                continue
            self._deadline_retained_timers.pop(timer_id, None)
            self._cleanup_retained_timers.discard(timer_id)
            self._expired_timer_versions.pop(timer_id, None)
            self._expired_timer_records.pop(timer_id, None)
            self._expired_trackers.pop(timer_id)()

    @classmethod
    def _timer_identities(cls, timer, item_key=None) -> list:
        """Return the stable identities a timer record exposes, in order."""
        if not isinstance(timer, dict):
            return []
        identities = []
        for identity in (timer.get("id"), timer.get("notificationIndex"), item_key):
            if identity is not None and identity not in identities:
                identities.append(identity)
        return identities

    @classmethod
    def _timer_run_keys(cls, timer, item_key=None) -> list[tuple]:
        """Return run keys for each stable identity of a timer record."""
        version = timer.get("version") if isinstance(timer, dict) else None
        return [
            (identity, version) for identity in cls._timer_identities(timer, item_key)
        ]

    @classmethod
    def _timer_run_key(cls, timer, item_key=None) -> tuple[object | None, str | None]:
        """Return the primary run key for a timer record."""
        keys = cls._timer_run_keys(timer, item_key)
        return keys[0] if keys else (None, None)

    def _timer_item_key(self, timer):
        """Return the snapshot key for a timer record, when present."""
        if not isinstance(timer, dict):
            return None
        for item_key, candidate in self._all:
            if candidate is timer or candidate == timer:
                return item_key
        return None

    @staticmethod
    def _merge_cancelled_version(versions) -> str | None:
        """Return the most conservative cancelled version from candidates."""
        numeric = []
        for version in versions:
            if version is None:
                continue
            try:
                numeric.append((int(version), version))
            except (TypeError, ValueError):
                return version
        return max(numeric, key=lambda item: item[0])[1] if numeric else None

    @staticmethod
    def _version_is_newer(cancelled_version, version) -> bool:
        """Return whether an incoming numeric run version is strictly newer."""
        if version is None:
            return False
        try:
            incoming = int(version)
        except (TypeError, ValueError):
            return False
        if cancelled_version is None:
            return True
        try:
            return incoming > int(cancelled_version)
        except (TypeError, ValueError):
            return False

    def _matching_cancelled_entries(self, timer, item_key=None) -> list[tuple]:
        """Return cancellation entries matching any timer identity."""
        identities = set(self._timer_identities(timer, item_key))
        if not identities:
            return []
        return [
            canonical
            for canonical, known in self._cancelled_timer_runs.items()
            if canonical[0] in identities or identities & set(known)
        ]

    def _touch_cancelled_identities(self, canonical, identities) -> None:
        """Refresh identities and recency for one cancellation entry."""
        known = self._cancelled_timer_runs.pop(canonical)
        for identity in identities:
            known.pop(identity, None)
            known[identity] = None
        while len(known) > _MAX_CANCELLED_TIMER_IDENTITIES:
            known.pop(next(iter(known)))
        self._cancelled_timer_runs[canonical] = known

    def _is_timer_cancelled(self, timer, item_key=None) -> bool:
        """Return whether any identity of this timer run is cancelled."""
        if self._type != "Timer":
            return False
        matched = self._matching_cancelled_entries(timer, item_key)
        if not matched:
            return False
        version = timer.get("version")
        active = [
            canonical
            for canonical in matched
            if not self._version_is_newer(canonical[1], version)
        ]
        if not active:
            identities = set(self._timer_identities(timer, item_key))
            for canonical in matched:
                identities.update(self._cancelled_timer_runs.pop(canonical, None) or ())
            for identity in identities:
                if identity in self._running_timer_runs and self._version_is_newer(
                    self._running_timer_runs[identity], version
                ):
                    self._running_timer_runs[identity] = version
            return False
        if len(matched) > 1:
            self._remember_timer_run_cancelled(timer, item_key)
            return True
        self._touch_cancelled_identities(
            active[0], self._timer_identities(timer, item_key)
        )
        return True

    def _remember_timer_run_cancelled(self, timer, item_key=None):
        """Record one cancelled run with all observed identities atomically."""
        if item_key is None:
            item_key = self._timer_item_key(timer)
        identities = self._timer_identities(timer, item_key)
        if not identities:
            return None
        matched = self._matching_cancelled_entries(timer, item_key)
        versions = [timer.get("version")]
        versions.extend(canonical[1] for canonical in matched)
        merged_identities: dict[object, None] = {}
        for canonical in matched:
            for identity in self._cancelled_timer_runs.pop(canonical):
                merged_identities.pop(identity, None)
                merged_identities[identity] = None
        for identity in identities:
            merged_identities.pop(identity, None)
            merged_identities[identity] = None
        primary = matched[0][0] if matched else identities[0]
        canonical = (primary, self._merge_cancelled_version(versions))
        merged_identities[primary] = None
        while len(merged_identities) > _MAX_CANCELLED_TIMER_IDENTITIES:
            merged_identities.pop(next(iter(merged_identities)))
        self._cancelled_timer_runs[canonical] = merged_identities
        while len(self._cancelled_timer_runs) > _MAX_FIRED_TIMER_RUNS:
            self._cancelled_timer_runs.pop(next(iter(self._cancelled_timer_runs)), None)
        return canonical

    def _forget_timer_run_cancelled(self, timer, item_key=None, version=None) -> None:
        """Forget the cancelled entry for this timer's resolved run version."""
        if item_key is None:
            item_key = self._timer_item_key(timer)
        for canonical in self._matching_cancelled_entries(timer, item_key):
            if canonical[1] == version:
                self._cancelled_timer_runs.pop(canonical, None)

    def _is_cleanup_protected_timer(self, timer: dict, item_key=None) -> bool:
        """Return whether this timer matches a cleanup-protected completion."""
        if not self._cleanup_retained_timers:
            return False
        identities = set(self._timer_identities(timer, item_key))
        if not identities:
            return False
        version = timer.get("version") if isinstance(timer, dict) else None
        for timer_id in self._cleanup_retained_timers:
            if self._expired_timer_versions.get(timer_id) != version:
                continue
            if timer_id in identities:
                return True
            record = self._expired_timer_records.get(timer_id)
            if record is None:
                continue
            record_item_key, record_timer = record
            if identities & set(self._timer_identities(record_timer, record_item_key)):
                return True
        return False

    def _can_cancel_timer(self, timer: dict, item_key=None) -> bool:
        """Distinguish a running timer from cleanup of an already-finished one."""
        remaining = timer.get("remainingTime")
        return (
            self._type == "Timer"
            and self._timer_run_key(timer, item_key)[0] is not None
            and not (isinstance(remaining, (int, float)) and remaining <= 0)
        )

    def begin_timer_cancellation(
        self, timer: dict, item_key=None
    ) -> _PendingTimerCancellation | None:
        """Hold a due event while the deletion outcome is unknown."""
        if self.hass is None:
            return None
        if item_key is None:
            item_key = self._timer_item_key(timer)
        if not self._can_cancel_timer(timer, item_key):
            timer_id, version = timer.get("id"), timer.get("version")
            remaining = timer.get("remainingTime")
            if (
                self._type == "Timer"
                and timer_id is not None
                and isinstance(remaining, (int, float))
                and remaining <= 0
            ):
                # Cleanup of a known-finished run must not drop its due event
                # when the deletion refresh omits the notification.
                if (
                    self._tracker
                    and self._next
                    and self._timer_run_key(self._next) == (timer_id, version)
                ):
                    self._keep_expired_timer_event(
                        timer_id,
                        version=version,
                        timer=timer,
                        item_key=item_key,
                    )
                if (
                    timer_id in self._expired_trackers
                    and self._expired_timer_versions.get(timer_id) == version
                ):
                    self._cleanup_retained_timers.add(timer_id)
            return None
        key = self._timer_run_key(timer, item_key)
        pending = self._pending_timer_cancellations.get(key)
        if pending is not None and pending.reconcile_after is not None:
            if not pending.detached and not (key[1] is None and pending.removed):
                # Retrying an unresolved deletion must keep its held event.
                pending.stop_reconciliation()
                return pending
            pending.detached = True
            self.finish_timer_cancellation(pending, success=True)
        pending = _PendingTimerCancellation(timer.copy(), item_key=item_key)
        self._pending_timer_cancellations[key] = pending
        return pending

    def finish_timer_cancellation(
        self, pending, *, success: bool | None, confirmed_absent: bool = False
    ) -> None:
        """Resolve a deletion, or hold its event until reconciliation."""
        if pending is None:
            return
        key = self._timer_run_key(pending.timer, pending.item_key)
        if self._pending_timer_cancellations.get(key) is not pending:
            return
        pending.stop_reconciliation()
        if self.hass is None:
            del self._pending_timer_cancellations[key]
            return
        if success is None:
            pending.reconcile_after = monotonic()

            @callback
            def reconciliation_timeout(_now) -> None:
                if pending.cancel_reconciliation is not cancel:
                    return
                pending.cancel_reconciliation = None
                # No fresh snapshot confirmed removal. Fail open once rather
                # than suppressing the expiration indefinitely.
                self.finish_timer_cancellation(pending, success=False)

            cancel = async_call_later(
                self.hass, _TIMER_CANCELLATION_RECONCILE_TIMEOUT, reconciliation_timeout
            )
            pending.cancel_reconciliation = cancel
            return
        del self._pending_timer_cancellations[key]
        if success:
            if not pending.detached:
                self.mark_timer_cancelled(pending.timer, pending.item_key)
                # A versionless run may already have disappeared during the write.
                pending_keys = set(
                    self._timer_run_keys(pending.timer, pending.item_key)
                )
                if key[1] is None and (
                    confirmed_absent
                    or not any(
                        pending_keys & set(self._timer_run_keys(timer, item_key))
                        for item_key, timer in self._all
                    )
                ):
                    self._forget_timer_run_cancelled(pending.timer, pending.item_key)
                    if (
                        confirmed_absent
                        and self._next
                        and (
                            self._timer_run_key(self._next, self._next_item_key) == key
                            or pending_keys
                            & set(self._timer_run_keys(self._next, self._next_item_key))
                        )
                    ):
                        # A coalesced restart may have an identical record.
                        # Treat it as a new selection even if _all is stale.
                        self._next = None
                        self._next_item_key = None
        elif pending.due is not None:
            self._trigger_timer_event(*pending.due)

    def _reconcile_timer_cancellations(self) -> None:
        """Resolve ambiguous deletions from a read started after the write."""
        if not any(
            pending.reconcile_after is not None
            for pending in self._pending_timer_cancellations.values()
        ):
            return
        read_started = self._runtime_data().get("notifications_read_started", 0.0)
        timer_entries = self._published_timer_entries()
        for key, pending in list(self._pending_timer_cancellations.items()):
            if (
                pending.reconcile_after is None
                or read_started < pending.reconcile_after
            ):
                continue
            matching = [
                timer
                for item_key, timer in timer_entries
                if self._timer_runs_overlap(
                    timer, item_key, pending.timer, pending.item_key
                )
            ]
            if (
                key[1] is None
                and pending.removed
                and any((timer.get("remainingTime") or 0) > 0 for timer in matching)
            ):
                pending.detached = True
            self.finish_timer_cancellation(
                pending,
                success=pending.detached or not matching,
                confirmed_absent=not matching,
            )

    def mark_timer_cancelled(self, timer: dict, item_key=None) -> None:
        """Suppress events for an acknowledged cancellation, even before refresh."""
        if item_key is None:
            item_key = self._timer_item_key(timer)
        if not self._can_cancel_timer(timer, item_key):
            return
        key = self._timer_run_key(timer, item_key)
        timer_id, version = key
        if self._is_cleanup_protected_timer(timer, item_key):
            # Keep the protected completion, but do not let a separate active
            # alias callback for the same run fire as well.
            if (
                self._tracker
                and self._next
                and (
                    self._next is timer
                    or self._timer_runs_overlap(
                        self._next, self._next_item_key, timer, item_key
                    )
                )
            ):
                tracker, self._tracker = self._tracker, None
                tracker()
            return
        self._remember_timer_run_cancelled(timer, item_key)

        # Invalidate the actual callback as well, including one already queued.
        # A versionless cancellation marker can then be retired on removal.
        if (
            self._tracker
            and self._next
            and (
                self._next is timer
                or self._is_timer_cancelled(self._next, self._next_item_key)
            )
        ):
            tracker, self._tracker = self._tracker, None
            tracker()
        if (
            timer_id in self._expired_trackers
            and self._expired_timer_versions.get(timer_id) == version
        ):
            self._expired_trackers.pop(timer_id)()
            self._deadline_retained_timers.pop(timer_id, None)
            self._cleanup_retained_timers.discard(timer_id)
            self._expired_timer_versions.pop(timer_id, None)
            self._expired_timer_records.pop(timer_id, None)

    def _forget_removed_versionless_cancellations(self) -> None:
        """Allow a new versionless run after the cancelled timer disappears."""
        present_runs = {
            key
            for item_key, timer in self._all
            for key in self._timer_run_keys(timer, item_key)
        }
        present_identities = {
            identity
            for item_key, timer in self._all
            for identity in self._timer_identities(timer, item_key)
        }
        for canonical, identities in list(self._cancelled_timer_runs.items()):
            if canonical[1] is None and not (
                ({canonical[0]} | set(identities)) & present_identities
            ):
                self._cancelled_timer_runs.pop(canonical, None)
        for key, pending in self._pending_timer_cancellations.items():
            if key[1] is not None:
                continue
            pending_keys = set(self._timer_run_keys(pending.timer, pending.item_key))
            if not (pending_keys & present_runs):
                pending.removed = True
            elif pending.removed and any(
                pending_keys & set(self._timer_run_keys(timer, item_key))
                and (timer.get("remainingTime") or 0) > 0
                for item_key, timer in self._all
            ):
                # A new versionless run must not inherit the old in-flight gate.
                pending.detached = True

    def _trigger_timer_event(self, time_date, event) -> None:
        """Fire the event of a notification once for the run it ended."""
        timer_id, version = event[1].get("id"), event[1].get("version")
        if self._type == "Timer":
            key = self._timer_run_key(event[1], event[0])
            if self._is_timer_cancelled(event[1], event[0]):
                return
            pending = self._pending_timer_cancellations.get(key)
            if pending is None:
                pending = next(
                    (
                        candidate
                        for candidate in self._pending_timer_cancellations.values()
                        if self._timer_runs_overlap(
                            event[1],
                            event[0],
                            candidate.timer,
                            candidate.item_key,
                        )
                    ),
                    None,
                )
            if pending is not None and not pending.detached:
                if pending.due is None:
                    pending.due = (time_date, event)
                return
        # Without an id or a version one run cannot be told apart from another.
        if self._type == "Timer" and timer_id is not None and version is not None:
            run = (timer_id, version)
            if run in self._fired_timer_runs:
                return
            self._fired_timer_runs[run] = None
            if len(self._fired_timer_runs) > _MAX_FIRED_TIMER_RUNS:
                del self._fired_timer_runs[next(iter(self._fired_timer_runs))]
        self._trigger_event(time_date, event=event)

    def _fire_timers_that_ran_out_unselected(self, previous_active) -> None:
        """Fire the event of a timer that reached zero while it was not next."""
        # Only the next timer has an event scheduled, so another timer that was
        # still running at the last refresh and is now at zero never got one.
        was_running = {
            item[1].get("id")
            for item in previous_active
            if item[1] is not self._prior_value
            and (item[1].get(self._sensor_property) or 0) > 0
        }
        for item in self._active:
            # A stale reading keeps the version of the run that already fired;
            # restarting the timer changes it.
            if item[1].get("id") in was_running and self._timer_ran_out(item[1]):
                self._trigger_timer_event(dt.utcnow(), item)

    def _runtime_data(self):
        """Return the runtime data of the account that owns this sensor."""
        return get_account(
            self.hass,
            self._account,
            getattr(getattr(self._client, "_login", None), "url", None),
        )

    def _published_timer_entries(self) -> list[tuple[object, dict]]:
        """Return (key, timer) pairs in the published snapshot."""
        notifications = self._runtime_data().get("notifications", {})
        serial = self._client.device_serial_number
        timers = safe_get(notifications, [serial, "Timer"], {})
        return list(timers.items()) if isinstance(timers, dict) else []

    def _published_timers(self) -> list:
        """Return this device's timers in the published snapshot."""
        return [timer for _, timer in self._published_timer_entries()]

    def _timer_runs_overlap(self, timer, item_key, other_timer, other_item_key) -> bool:
        """Return whether two timer records share a run identity and version."""
        if not isinstance(timer, dict) or not isinstance(other_timer, dict):
            return False
        return bool(
            set(self._timer_run_keys(timer, item_key))
            & set(self._timer_run_keys(other_timer, other_item_key))
        )

    def _remember_running_timer_runs(self, timers) -> None:
        """Remember the version each timer was last seen running with."""
        for timer in timers:
            timer_id, version = timer.get("id"), timer.get("version")
            if timer_id is None:
                continue
            if timer.get("status") != "ON":
                self._running_timer_runs.pop(timer_id, None)
            elif (timer.get(self._sensor_property) or 0) > 0:
                self._running_timer_runs.pop(timer_id, None)
                if version is None:
                    continue
                self._running_timer_runs[timer_id] = version
                if len(self._running_timer_runs) > _MAX_FIRED_TIMER_RUNS:
                    del self._running_timer_runs[next(iter(self._running_timer_runs))]
            elif self._running_timer_runs.get(timer_id) != version:
                self._running_timer_runs.pop(timer_id, None)

    def _fire_timers_from_superseded(self, snapshot: dict) -> None:
        """Fire for runs that only a dropped response shows as finished."""
        serial = self._client.device_serial_number
        current = self._published_timers()
        for item in safe_get(snapshot, [serial, "Timer"], {}).items():
            timer_id, version = item[1].get("id"), item[1].get("version")
            remaining = item[1].get(self._sensor_property)
            if (
                version is None
                or self._running_timer_runs.get(timer_id) != version
                or item[1].get("status") != "ON"
                or isinstance(remaining, bool)
                or not isinstance(remaining, int | float)
                or (isinstance(remaining, float) and not math.isfinite(remaining))
                or remaining > 0
            ):
                continue
            if any(
                newer.get("id") == timer_id
                and (
                    newer.get("version") != version
                    or newer.get("status") != "ON"
                    or (newer.get(self._sensor_property) or 0) > 0
                )
                for newer in current
            ):
                continue
            self._trigger_timer_event(dt.utcnow(), item)

    def _process_raw_notifications(self):
        # Build full list for this device/type
        self._all = (
            list(map(self._fix_alarm_date_time, self._n_dict.items()))
            if self._n_dict
            else []
        )
        self._all = list(map(self._normalize_alarm_snooze_state, self._all))
        self._all = list(map(self._update_recurring_alarm, self._all))
        self._all = sorted(self._all, key=lambda x: x[1][self._sensor_property])

        # DEBUG: log ALL notifications for this device/type
        if self._debug and self._all:
            try:
                summary_all = [
                    {
                        "id": v.get("id"),
                        "status": v.get("status"),
                        self._sensor_property: v.get(self._sensor_property),
                        "snoozedToTime": v.get("snoozedToTime"),
                        "lastUpdatedDate": v.get("lastUpdatedDate"),
                        "type": v.get("type"),
                    }
                    for _, v in self._all
                ]
            except (KeyError, TypeError, AttributeError) as exc:
                summary_all = f"<error building summary_all: {exc}>"

            _LOGGER.debug(
                "%s: %s %s ALL notifications: %s",
                hide_email(self._account),
                hide_serial(self._client.device_serial_number),
                self._type,
                summary_all,
            )
        elif getattr(self, "_debug", False):
            _LOGGER.debug(
                "%s: %s %s has no notifications (_n_dict empty)",
                hide_email(self._account),
                hide_serial(self._client.device_serial_number),
                self._type,
            )

        # Previous "next" for change detection
        self._prior_value = self._next if self._active else None
        prior_item_key = self._next_item_key if self._active else None

        now = dt.now()

        previous_active = self._active
        # Filter ACTIVE (ON / SNOOZED, excluding expired snoozes)
        self._active = list(
            filter(lambda item: self._is_active_notification(item, now), self._all)
        )

        self._drop_stale_expired_timer_events()

        if self._type == "Alarm":
            self._next = self._select_next_alarm(now)
        elif self._type == "Timer":
            self._forget_removed_versionless_cancellations()
            self._remember_running_timer_runs(item[1] for item in self._all)
            self._fire_timers_that_ran_out_unselected(previous_active)
            self._next = self._select_next_timer()
            self._next_item_key = next(
                (item_key for item_key, timer in self._active if timer is self._next),
                None,
            )
        else:
            self._next = self._active[0][1] if self._active else None

        # DEBUG: log ACTIVE set and which one we picked as next
        if self._debug and self._active:
            try:
                summary_active = [
                    {
                        "id": v.get("id"),
                        "status": v.get("status"),
                        self._sensor_property: v.get(self._sensor_property),
                        "snoozedToTime": v.get("snoozedToTime"),
                        "lastUpdatedDate": v.get("lastUpdatedDate"),
                        "type": v.get("type"),
                    }
                    for _, v in self._active
                ]
            except (KeyError, TypeError, AttributeError) as exc:
                summary_active = f"<error building summary_active: {exc}>"

            _LOGGER.debug(
                "%s: %s %s ACTIVE notifications: %s | picked next=%s",
                hide_email(self._account),
                hide_serial(self._client.device_serial_number),
                self._type,
                summary_active,
                self._next.get("id") if self._next else None,
            )
        elif getattr(self, "_debug", False):
            _LOGGER.debug(
                "%s: %s %s has no ACTIVE notifications (all=%s)",
                hide_email(self._account),
                hide_serial(self._client.device_serial_number),
                self._type,
                len(self._all),
            )

        # Track dismissal and schedule events (existing behavior)
        alarm = next(
            (alarm[1] for alarm in self._all if alarm[1].get("id") == self._amz_id),
            None,
        )
        if alarm_just_dismissed(alarm, self._status, self._version):
            self._dismissed = dt.now().isoformat()

        previous_value = self._attr_native_value
        if (
            self._type == "Timer"
            and self._next == self._prior_value
            and previous_value is not None
        ):
            self._attr_native_value = previous_value
        else:
            self._attr_native_value = self._process_state(self._next)
        self._status = self._next.get("status", "OFF") if self._next else "OFF"
        self._version = self._next.get("version", "0") if self._next else None
        amz_id = self._next.get("id") if self._next else None
        if amz_id != self._amz_id:
            self._prior_amz_id = self._amz_id
        self._amz_id = amz_id

        if self._attr_native_value is None or self._next != self._prior_value:
            prior_expired = (
                self._type == "Timer"
                and previous_value is not None
                and dt.as_utc(previous_value) <= dt.utcnow()
            )
            if self._tracker:
                if self._timer_ran_out(self._prior_value):
                    # Amazon can report the timer at zero before its callback
                    # runs; its event still has to fire once unless a newer run
                    # replaced it, as already set.
                    version = self._prior_value.get("version")
                    zero_timer = self._timer_at_zero(self._prior_value["id"])
                    if zero_timer is not None and zero_timer.get("version") == version:
                        self._keep_expired_timer_event(
                            self._prior_value["id"],
                            version=version,
                            timer=self._prior_value,
                            item_key=prior_item_key,
                        )
                elif (
                    prior_expired
                    and self._prior_value is not None
                    and self._prior_value.get("id") is not None
                    and not any(
                        item[1].get("id") == self._prior_value["id"]
                        for item in self._all
                    )
                ):
                    self._keep_expired_timer_event(
                        self._prior_value["id"],
                        deadline_retained=True,
                        version=self._prior_value.get("version"),
                        timer=self._prior_value,
                        item_key=prior_item_key,
                    )
            # cancel any event triggers
            if self._tracker:
                _LOGGER.debug("%s: Cancelling old event", self)
                self._tracker()
                self._tracker = None
            if self._attr_native_value is not None and self._status != "SNOOZED":
                _LOGGER.debug(
                    "%s: Scheduling event in %s",
                    self,
                    dt.as_utc(self._attr_native_value) - dt.utcnow(),
                )
                # _next is not always _active[0]: an alarm that already rang
                # can stay ON and still sort first.
                scheduled = next(item for item in self._active if item[1] is self._next)
                self._schedule_event(scheduled, dt.as_utc(self._attr_native_value))

    def _trigger_event(self, time_date, event=None) -> None:
        if event is None:
            event = self._active[0] if self._active else None
        _LOGGER.debug(
            "%s:Firing %s at %s",
            self,
            "alexa_media_notification_event",
            dt.as_local(time_date),
        )
        self.hass.bus.fire(
            "alexa_media_notification_event",
            event_data={
                "email": hide_email(self._account),
                "device": {"name": self.name, "entity_id": self.entity_id},
                "event": event,
            },
        )

    def _fix_alarm_date_time(self, value):
        if (
            self._sensor_property != "date_time"
            or not value
            or isinstance(value[1][self._sensor_property], datetime.datetime)
        ):
            return value
        naive_time = dt.parse_datetime(value[1][self._sensor_property])
        timezone = dt.get_time_zone(
            self._client._timezone  # pylint: disable=protected-access
        )
        if timezone and naive_time:
            value[1][self._sensor_property] = naive_time.replace(tzinfo=timezone)
        elif not naive_time:
            # this is typically an older alarm
            value[1][self._sensor_property] = datetime.datetime.fromtimestamp(
                value[1]["alarmTime"] / 1000, tz=LOCAL_TIMEZONE
            )
            _LOGGER.warning(
                "There is an old format alarm on %s set for %s. "
                " This alarm should be removed in the Alexa app and recreated. ",
                self._client.device_name,
                dt.as_local(value[1][self._sensor_property]),
            )
        else:
            _LOGGER.warning(
                "%s is returning erroneous data. "
                "Returned times may be wrong. "
                "Please confirm the timezone in the Alexa app is correct. "
                "Debugging info: \nRaw: %s \nNaive Time: %s "
                "\nTimezone: %s",
                self._client.device_name,
                value[1],
                naive_time,
                self._client._timezone,  # pylint: disable=protected-access
            )
        return value

    def _update_recurring_alarm(self, value):
        if getattr(self, "_debug", False):
            _LOGGER.debug("Sensor value %s", value)
        # A timer holds a duration; rounding would turn under 500 ms into zero.
        if self._sensor_property == "remainingTime":
            return value
        next_item = value[1]
        alarm = next_item[self._sensor_property]
        reminder = None
        recurrence = []
        if isinstance(next_item[self._sensor_property], (int, float)):
            reminder = True
            alarm = dt.as_local(
                self._round_time(
                    datetime.datetime.fromtimestamp(alarm / 1000, tz=LOCAL_TIMEZONE)
                )
            )
        alarm_status = next_item.get("status")
        alarm_on = alarm_status == "ON"
        alarm_snoozed = alarm_status == "SNOOZED"

        # Preserve snoozed alarms exactly as normalized above.
        if alarm_snoozed:
            if reminder:
                alarm = dt.as_timestamp(alarm) * 1000
            if alarm != next_item[self._sensor_property]:
                next_item[self._sensor_property] = alarm
            return value

        r_rule_data = next_item.get("rRuleData")
        if r_rule_data:
            next_trigger_times = r_rule_data.get("nextTriggerTimes")
            weekdays = r_rule_data.get("byWeekDays")
            if next_trigger_times:
                alarm = next_trigger_times[0]
            elif weekdays:
                for day in weekdays:
                    recurrence.append(RECURRING_DAY[day])
        else:
            recurring_pattern = next_item.get("recurringPattern")
            recurrence = RECURRING_PATTERN_ISO_SET.get(recurring_pattern)
        while (
            alarm_on
            and recurrence
            and alarm.isoweekday() not in recurrence
            and alarm < dt.now()
        ):
            alarm += datetime.timedelta(days=1)
        if reminder:
            alarm = dt.as_timestamp(alarm) * 1000
        if alarm != next_item[self._sensor_property]:
            _LOGGER.debug(
                "%s with recurrence %s set to %s",
                next_item["type"],
                recurrence,
                alarm,
            )
        next_item[self._sensor_property] = alarm
        return value

    @staticmethod
    def _round_time(value: datetime.datetime) -> datetime.datetime:
        precision = datetime.timedelta(seconds=1).total_seconds()
        seconds = (value - value.min.replace(tzinfo=value.tzinfo)).seconds
        rounding = (seconds + precision / 2) // precision * precision
        return value + datetime.timedelta(0, rounding - seconds, -value.microsecond)

    async def async_added_to_hass(self):
        """Store register state change callback."""
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        self._process_raw_notifications()
        # Register event handler on bus
        self._listener = async_dispatcher_connect(
            self.hass,
            f"{ALEXA_DOMAIN}_{hide_email(self._account)}"[0:32],
            self._handle_event,
        )
        await self.async_update()

    async def async_will_remove_from_hass(self):
        """Prepare to remove entity."""
        # Register event handler on bus
        self._listener()
        if self._tracker:
            self._tracker()
        for cancel in list(self._expired_trackers.values()):
            cancel()
        self._expired_trackers.clear()
        self._deadline_retained_timers.clear()
        self._cleanup_retained_timers.clear()
        self._expired_timer_versions.clear()
        self._expired_timer_records.clear()
        for pending in self._pending_timer_cancellations.values():
            pending.stop_reconciliation()
        self._pending_timer_cancellations.clear()

    @staticmethod
    def _notification_matches(notification_id, timer, item_key=None) -> bool:
        """Return whether a DELETE notification id matches this timer record."""
        if not isinstance(timer, dict):
            return False
        return notification_id in (
            timer.get("id"),
            timer.get("notificationIndex"),
            item_key,
        )

    def _cancel_retained_timer_notification(self, notification_id) -> bool:
        """Cancel a retained expired callback matched by a DELETE push."""
        cancelled = False
        for timer_id, cancel in list(self._expired_trackers.items()):
            version = self._expired_timer_versions.get(timer_id)
            record = self._expired_timer_records.get(timer_id)
            if record is not None:
                item_key, timer = record
            else:
                item_key, timer = None, {
                    "id": timer_id,
                    "notificationIndex": timer_id,
                    "version": version,
                }
            if not self._notification_matches(notification_id, timer, item_key):
                continue
            if self._is_cleanup_protected_timer(timer, item_key):
                continue
            self._remember_timer_run_cancelled(timer, item_key)
            cancel()
            self._expired_trackers.pop(timer_id, None)
            self._deadline_retained_timers.pop(timer_id, None)
            self._cleanup_retained_timers.discard(timer_id)
            self._expired_timer_versions.pop(timer_id, None)
            self._expired_timer_records.pop(timer_id, None)
            cancelled = True
        return cancelled

    def _handle_delete_timer_push(self, notification_id) -> None:
        """Suppress a timer run when Alexa pushes a DELETE notification.

        DELETE payloads carry no run version, so a delayed DELETE from a prior
        run sharing the same id or notification index is conservatively applied
        to the currently matching run.
        """
        if self._type != "Timer" or notification_id in (None, ""):
            return
        handled_keys = set()
        for key, pending in list(self._pending_timer_cancellations.items()):
            if not self._notification_matches(
                notification_id, pending.timer, pending.item_key
            ):
                continue
            detached = pending.detached
            self.finish_timer_cancellation(pending, success=True)
            if not detached:
                handled_keys.update(
                    self._timer_run_keys(pending.timer, pending.item_key)
                )
        matches = [
            (item_key, timer)
            for item_key, timer in self._all
            if self._notification_matches(notification_id, timer, item_key)
        ]
        for item_key, timer in matches:
            if self._is_timer_cancelled(timer, item_key):
                continue
            if all(
                key not in handled_keys for key in self._timer_run_keys(timer, item_key)
            ) and self._can_cancel_timer(timer, item_key):
                self.mark_timer_cancelled(timer, item_key)
        self._cancel_retained_timer_notification(notification_id)

    @callback
    def _handle_event(self, event):
        """Handle events.

        This will update PUSH_ACTIVITY, NOTIFICATION_UPDATE,
        PUSH_DOPPLER_CONNECTION_CHANGE, or a global notifications refresh
        event to see if the sensor should be updated.
        """
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass

        # Global refresh: any time we rebuild the notifications snapshot
        if "notifications_refreshed" in event:
            _LOGGER.debug("Force-refreshing notification sensor %s", self)
            if self._type == "Timer":
                # Another snapshot may be published before this one is processed.
                self._reconcile_timer_cancellations()
                self._remember_running_timer_runs(self._published_timers())
            self.schedule_update_ha_state(True)
            return

        if "superseded_notifications" in event:
            if self._type != "Timer":
                return
            # Entries with the same email listen on the same signal.
            entry = self._runtime_data().get("config_entry")
            if entry is not None and event.get("config_entry_id") == entry.entry_id:
                self._fire_timers_from_superseded(event["superseded_notifications"])
            return

        if "alarm_dismissed" in event:
            alarm = event["alarm_dismissed"]
            if (
                self._type == "Alarm"
                and alarm["deviceSerialNumber"] == self._client.device_serial_number
                and alarm.get("id") is not None
                # The newer snapshot may already have moved on from this alarm.
                and alarm["id"] in (self._amz_id, self._prior_amz_id)
            ):
                self._dismissed = dt.now().isoformat()
                self.schedule_update_ha_state()
            return

        if "notification_update" in event:
            update = event["notification_update"]
            if (
                update["dopplerId"]["deviceSerialNumber"]
                == self._client.device_serial_number
            ):
                if str(update.get("eventType", "")).upper() == "DELETE":
                    self._handle_delete_timer_push(update.get("notificationId"))
                _LOGGER.debug("Updating sensor %s from notification_update", self)
                self.schedule_update_ha_state(True)

        if "push_activity" in event:
            if (
                event["push_activity"]["key"]["serialNumber"]
                == self._client.device_serial_number
            ):
                _LOGGER.debug("Updating sensor %s from push_activity", self)
                self.schedule_update_ha_state(True)

        if "player_state" in event:
            # PUSH_DOPPLER_CONNECTION_CHANGE: the media player has just
            # updated client.available, so write the new availability
            player_state = event["player_state"]
            if (
                player_state
                and "dopplerConnectionState" in player_state
                and player_state["dopplerId"]["deviceSerialNumber"]
                == self._client.device_serial_number
            ):
                _LOGGER.debug("Updating sensor %s from player_state", self)
                self.schedule_update_ha_state(True)

    @property
    def hidden(self):
        """Return whether the sensor should be hidden."""
        return self.state is None

    @property
    def available(self) -> bool:
        """Return the availability of the client."""
        return self._client.available

    @property
    def should_poll(self):
        """Return the polling state."""
        return not is_http2_enabled(
            self.hass,
            self._account,
            getattr(getattr(self._client, "_login", None), "url", None),
        )

    def _process_state(self, value) -> Optional[datetime.datetime]:
        return dt.as_local(value[self._sensor_property]) if value else None

    async def async_update(self):
        """Update state."""
        try:
            if not self.enabled:
                return
        except AttributeError:
            pass
        account_dict = get_account(
            self.hass,
            self._account,
            getattr(getattr(self._client, "_login", None), "url", None),
        )
        notifications = account_dict.get("notifications")
        if notifications is None:
            _LOGGER.debug(
                "%s: No notifications found in account_dict yet; skipping update",
                self,
            )
            self._timestamp = None
            self._n_dict = None
            self._process_raw_notifications()
            try:
                self.schedule_update_ha_state()
            except NoEntitySpecifiedError:
                pass
            return

        # Normal path: notifications dict present
        self._timestamp = notifications.get("process_timestamp")

        device_notifications = notifications.get(self._client.device_serial_number, {})
        self._n_dict = device_notifications.get(self._type, {})
        self._process_raw_notifications()
        try:
            self.schedule_update_ha_state()
        except NoEntitySpecifiedError:
            pass  # we ignore this due to a harmless startup race condition

    @property
    def recurrence(self):
        """Return the recurrence pattern of the sensor."""
        return (
            RECURRING_PATTERN.get(self._next.get("recurringPattern"))
            if self._next
            else None
        )

    @property
    def extra_state_attributes(self):
        """Return additional attributes."""
        attr = {
            "recurrence": self.recurrence,
            "process_timestamp": (
                dt.as_local(self._timestamp).isoformat() if self._timestamp else None
            ),
            "prior_value": self._process_state(self._prior_value),
            "total_active": len(self._active),
            "total_all": len(self._all),
            "status": self._status,
            "dismissed": self._dismissed,
        }

        # Optional lightweight debug/introspection view
        # Only include a small subset and rely on _unrecorded_attributes
        # so this doesn't end up in the recorder DB.
        def _serialize_entry(entry: dict) -> dict:
            """Serialize a single alarm/timer/reminder entry into a compact dict."""
            if not entry:
                return {}
            when = entry.get(self._sensor_property)
            if isinstance(when, datetime.datetime):
                when_val = dt.as_local(when).isoformat()
            else:
                when_val = when

            # Labels are type-specific in Alexa's payload; resolve to a single generic key.
            label_key = self._LABEL_KEY_MAP.get(self._type)
            label = entry.get(label_key) if label_key else None

            data = {
                "id": entry.get("id"),
                "label": label,
                "status": entry.get("status"),
                "type": entry.get("type"),
                "version": entry.get("version"),
                self._sensor_property: when_val,
                "lastUpdatedDate": entry.get("lastUpdatedDate"),
            }
            if self._type == "Alarm":
                data["days"] = alarm_days(entry)
            return data

        if self._all:
            # Limit to a few entries so attributes stay small
            attr["brief"] = {
                "active": [_serialize_entry(v) for _, v in self._active[:12]],
                "all": [_serialize_entry(v) for _, v in self._all[:12]],
            }
            # Legacy alias attributes (for backwards compatibility with
            # cards/automations that relied on the previous sorted_* attributes).
            #
            # Historical behavior exposed the full notification dicts
            legacy_all = [v for _, v in self._all]
            legacy_active = [v for _, v in self._active]

            # Generic legacy names
            attr["sorted_all"] = legacy_all
            attr["sorted_active"] = legacy_active

            # Some consumers expect a single string label for the "next" item.
            # These keys are used by card-alexa-alarms-timers.
            if legacy_active:
                first = legacy_active[0]
                label_key = self._LABEL_KEY_MAP.get(self._type)
                if label_key:
                    attr[self._type.lower()] = first.get(label_key)

                    if self._type == "Reminder":
                        # Secondary reminder label (when present)
                        attr["reminder_sub_label"] = first.get("reminderSubLabel")
        return attr


class AlarmSensor(AlexaMediaNotificationSensor):
    """Representation of a Alexa Alarm sensor."""

    _attr_translation_key = "next_alarm"

    def __init__(self, client, n_json, account, debug: bool = False):
        """Initialize the Alexa sensor."""
        # Class info
        self._type = "Alarm"
        super().__init__(
            client,
            n_json,
            "date_time",
            account,
            f"next {self._type}",
            "mdi:alarm",
            debug=debug,
        )


class TimerSensor(AlexaMediaNotificationSensor):
    """Representation of a Alexa Timer sensor."""

    _attr_translation_key = "next_timer"

    def __init__(self, client, n_json, account, debug: bool = False):
        """Initialize the Alexa sensor."""
        # Class info
        self._type = "Timer"
        super().__init__(
            client,
            n_json,
            "remainingTime",
            account,
            f"next {self._type}",
            (
                "mdi:timer-outline"
                if (version.parse(HA_VERSION) >= version.parse("0.113.0"))
                else "mdi:timer"
            ),
            debug=debug,
        )

    def _process_state(self, value) -> Optional[datetime.datetime]:
        return (
            dt.as_local(
                self._timestamp
                + datetime.timedelta(milliseconds=value[self._sensor_property])
            )
            if value and self._timestamp
            else None
        )

    @property
    def paused(self) -> Optional[bool]:
        """Return the paused state of the sensor."""
        return self._next.get("status") == "PAUSED" if self._next else None

    @property
    def icon(self):
        """Return the icon of the sensor."""
        off_icon = (
            "mdi:timer-off-outline"
            if (version.parse(HA_VERSION) >= version.parse("0.113.0"))
            else "mdi:timer-off"
        )
        return self._attr_icon if not self.paused else off_icon

    @property
    def timer(self):
        """Return the timer of the sensor."""
        return self._next.get("timerLabel") if self._next else None

    @property
    def extra_state_attributes(self):
        """Return the scene state attributes."""
        attr = super().extra_state_attributes
        attr.update({"timer": self.timer})
        return attr


class ReminderSensor(AlexaMediaNotificationSensor):
    """Representation of a Alexa Reminder sensor."""

    _attr_translation_key = "next_reminder"

    def __init__(self, client, n_json, account, debug: bool = False):
        """Initialize the Alexa sensor."""
        self._type = "Reminder"
        super().__init__(
            client,
            n_json,
            "alarmTime",
            account,
            f"next {self._type}",
            "mdi:reminder",
            debug=debug,
        )

    def _process_state(self, value) -> Optional[datetime.datetime]:
        return (
            dt.as_local(
                super()._round_time(
                    datetime.datetime.fromtimestamp(
                        value[self._sensor_property] / 1000, tz=LOCAL_TIMEZONE
                    )
                )
            )
            if value
            else None
        )

    @property
    def reminder(self):
        """Return the reminder of the sensor."""
        return self._next.get("reminderLabel") if self._next else None

    @property
    def extra_state_attributes(self):
        """Return the scene state attributes."""
        attr = super().extra_state_attributes
        attr.update({"reminder": self.reminder})
        return attr
