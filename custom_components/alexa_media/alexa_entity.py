"""
Alexa Devices Entities.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Optional, TypedDict, TypeVar

from alexapy import AlexaAPI, AlexaLogin, hide_email
from alexapy.errors import AlexapyConnectionError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .helpers import safe_get

_LOGGER = logging.getLogger(__name__)
_LEGACY_MIXED_POLL_TIMEOUT = 8.0

# How long we keep "requested state" protected from stale coordinator values
# when capabilityStates do not include a usable timeOfSample.
_REQUESTED_STATE_TTL = timedelta(seconds=15)

# How long a retained sample may go unobserved before it is treated as unknown.
# A sample's own timeOfSample cannot be used for this: Alexa leaves the timestamp
# untouched while a reading does not change, so a stable 21 C room would be
# expired mid-afternoon. Age is measured from when we last saw it in a response.
_RETAINED_SAMPLE_TTL = timedelta(seconds=390)


def has_capability(
    appliance: dict[str, Any], interface_name: str, property_name: str
) -> bool:
    """Determine if an appliance from the Alexa network details offers a particular interface with enough support that is worth adding to Home Assistant.

    Args:
        appliance(dict[str, Any]): An appliance from a call to AlexaAPI.get_network_details
        interface_name(str): One of the interfaces documented by the Alexa Smart Home Skills API
        property_name(str): The property that matches the interface name.

    """
    for cap in appliance["capabilities"]:
        props = cap.get("properties")
        if (
            cap["interfaceName"] == interface_name
            and props
            and (props["retrievable"] or props["proactivelyReported"])
        ):
            for prop in props["supported"]:
                if prop["name"] == property_name:
                    return True
    return False


def is_hue_v1(appliance: dict[str, Any]) -> bool:
    """Determine if an appliance is managed via the Philips Hue v1 Hub.

    This check catches old Philips Hue bulbs and hubs, but critically, it also catches things pretending to be older
    Philips Hue bulbs and hubs. This includes things exposed by HA to Alexa using the emulated_hue integration.
    """
    return appliance.get("manufacturerName") == "Royal Philips Electronics"


def is_skill(appliance: dict[str, Any]) -> bool:
    namespace = safe_get(appliance, ["driverIdentity", "namespace"], "")
    return namespace and namespace == "SKILL"


def is_known_ha_bridge(appliance: dict[str, Any] | None) -> bool:
    """Test whether a bridge appliance is a known HA bridge to avoid creating loops."""

    if appliance is None:
        return False

    if appliance.get("manufacturerName") in ("t0bst4r", "Matterbridge"):
        return True

    # Identify Matter bridge hubs regardless of manufacturerName
    if "HUB" in appliance.get("applianceTypes", []):
        driver_ns = safe_get(appliance, ["driverIdentity", "namespace"], "")
        driver_id = safe_get(appliance, ["driverIdentity", "identifier"], "")
        if driver_ns == "AAA" and driver_id == "SonarCloudService":
            interfaces = {
                cap.get("interfaceName") for cap in appliance.get("capabilities", [])
            }
            if (
                "Alexa.Matter.NodeOperationalCredentials.FabricManagement" in interfaces
                or "Alexa.Commissionable" in interfaces
            ):
                return True

    return False


def is_local(appliance: dict[str, Any], *, allow_third_party: bool = True) -> bool:
    """Test whether locally connected.

    This is mainly present to prevent loops with the official Alexa integration.
    There is probably a better way to prevent that, but this works.
    """

    if appliance.get("connectedVia"):
        # connectedVia is a flag that determines which Echo devices holds the connection. Its blank for
        # skill derived devices and includes an Echo name for zigbee and local devices.
        return True

    # This catches the Echo/AVS devices. connectedVia isn't reliable in this case.
    # Only the first appears to get that set.
    if "ALEXA_VOICE_ENABLED" in appliance.get("applianceTypes", []):
        return not is_skill(appliance)

    # Ledvance/Sengled bulbs connected via bluetooth are hard to detect as locally connected
    # Amazon devices are not local but bypassing the local check allows for control by the integration
    # There is probably a better way, but this works for now.
    manufacturerNames = ["Ledvance", "Sengled", "Amazon"]
    if appliance.get("manufacturerName") in manufacturerNames:
        return not is_skill(appliance)

    # Allow common third-party smart home devices (SmartLife, SmartThings, Tuya, Koogeek, Tapo, etc.)
    # while explicitly excluding loopback bridges from Home Assistant, Node-RED, or Matterbridge.
    third_party_manufacturers = (
        "smartlife",
        "smartthings",
        "tuya",
        "koogeek",
        "tapo",
        "tp-link",
        "nanoleaf",
        "meross",
        "gosund",
        "broadlink",
        "govee",
        "lifx",
        "yeelight",
        "switchbot",
    )
    manufacturer = str(appliance.get("manufacturerName", "")).lower()
    if manufacturer:
        if any(
            loopback in manufacturer
            for loopback in (
                "node-red",
                "home assistant",
                "homeassistant",
                "matterbridge",
                "t0bst4r",
            )
        ):
            return False

        if allow_third_party and any(
            brand in manufacturer for brand in third_party_manufacturers
        ):
            return True

    # Zigbee devices are guaranteed to be local and have a particular pattern of id
    zigbee_pattern = re.compile(
        "AAA_SonarCloudService_([0-9A-F][0-9A-F]:){7}[0-9A-F][0-9A-F]", flags=re.I
    )
    return zigbee_pattern.fullmatch(appliance.get("applianceId", "")) is not None


def is_alexa_guard(appliance: dict[str, Any]) -> bool:
    """Is the given appliance the guard alarm system of an echo."""
    return appliance["modelName"] == "REDROCK_GUARD_PANEL" and has_capability(
        appliance, "Alexa.SecurityPanelController", "armState"
    )


def is_temperature_sensor(appliance: dict[str, Any]) -> bool:
    """Is the given appliance a supported non-AIAQM temperature sensor."""
    return (
        is_local(appliance)
        and has_capability(appliance, "Alexa.TemperatureSensor", "temperature")
        and appliance["friendlyDescription"] != "Amazon Indoor Air Quality Monitor"
    )


# Checks if air quality sensor
def is_air_quality_sensor(appliance: dict[str, Any]) -> bool:
    """Is the given appliance the Amazon Indoor Air Quality Monitor (AIAQM)."""
    return (
        appliance.get("friendlyDescription") == "Amazon Indoor Air Quality Monitor"
        and "AIR_QUALITY_MONITOR" in appliance.get("applianceTypes", [])
        and has_capability(appliance, "Alexa.RangeController", "rangeValue")
    )


def get_led_indicator_instance(appliance: dict[str, Any]) -> str | None:
    """Find a readable, writable LED toggle by its discovery resources."""
    for cap in appliance.get("capabilities", []):
        if cap.get("interfaceName") != "Alexa.ToggleController":
            continue
        props = cap.get("properties") or {}
        if not isinstance(props, dict):
            continue
        if props.get("retrievable") is not True or props.get("readOnly") is not False:
            continue
        supported = props.get("supported")
        if not isinstance(supported, list) or not any(
            isinstance(prop, dict) and prop.get("name") == "toggleState"
            for prop in supported
        ):
            continue
        instance = cap.get("instance")
        if not isinstance(instance, (str, int)) or isinstance(instance, bool):
            continue
        if not str(instance):
            continue
        for friendly in safe_get(cap, ["resources", "friendlyNames"], []):
            text = safe_get(friendly, ["value", "text"], "")
            if isinstance(text, str) and text.strip().casefold() in {
                "enable led indicator",
                "led indicator",
                "led",
            }:
                return str(instance)
    return None


def control_refused(response: Any) -> bool:
    """Return whether a Phoenix control response was refused or malformed.

    An empty or missing ``controlResponses`` is success; AlexaPy returns the
    raw response JSON and ``None`` when the request failed.
    """
    if not isinstance(response, dict):
        return True
    control_responses = response.get("controlResponses")
    if control_responses is None:
        return False
    if not isinstance(control_responses, list):
        return True
    return any(
        not isinstance(ctrl_resp, dict) or ctrl_resp.get("code") != "SUCCESS"
        for ctrl_resp in control_responses
    )


def is_light(appliance: dict[str, Any]) -> bool:
    """Is the given appliance a light controlled locally by an Echo."""
    return (
        is_local(appliance)
        and (
            "LIGHT" in appliance.get("applianceTypes", [])
            or (
                "SMARTPLUG" in appliance.get("applianceTypes", [])
                and appliance.get("customerDefinedDeviceType") == "LIGHT"
            )
        )
        and has_capability(appliance, "Alexa.PowerController", "powerState")
    )


def is_contact_sensor(appliance: dict[str, Any]) -> bool:
    """Is the given appliance a contact sensor controlled locally by an Echo."""
    return (
        is_local(appliance)
        and "CONTACT_SENSOR" in appliance.get("applianceTypes", [])
        and has_capability(appliance, "Alexa.ContactSensor", "detectionState")
    )


def is_switch(appliance: dict[str, Any]) -> bool:
    """Is the given appliance a switch controlled locally by an Echo, which is not redeclared as a light."""
    return (
        is_local(appliance)
        and (
            "SMARTPLUG" in appliance.get("applianceTypes", [])
            or "SWITCH" in appliance.get("applianceTypes", [])
        )
        and appliance.get("customerDefinedDeviceType") != "LIGHT"
        and has_capability(appliance, "Alexa.PowerController", "powerState")
    )


def get_friendliest_name(appliance: dict[str, Any]) -> str:
    """Find the best friendly name. Alexa seems to store manual renames in aliases. Prefer that one."""
    aliases = appliance.get("aliases", [])
    for alias in aliases:
        friendly = alias.get("friendlyName")
        if friendly:
            return friendly
    return appliance["friendlyName"]


def get_device_serial(appliance: dict[str, Any]) -> str | None:
    """Find the device serial id if it is present."""
    alexa_device_id_list = appliance.get("alexaDeviceIdentifierList", [])
    for alexa_device_id in alexa_device_id_list:
        if isinstance(alexa_device_id, dict):
            return alexa_device_id.get("dmsDeviceSerialNumber")
    return None


def get_device_bridge(
    appliance: dict[str, Any], appliances: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Find the bridge device for an appliance connected through e.g. a Matter bridge."""

    appliance_id = appliance.get("applianceId")
    if not isinstance(appliance_id, str) or "#" not in appliance_id:
        return None

    # HA Matter Hub bridged endpoints are identified by applianceId prefixes
    # of the form AAA_SonarCloudService_<bridgeId>#<childId>.
    bridge_id, _sep, _child = appliance_id.partition("#")

    if not bridge_id.startswith("AAA_SonarCloudService_"):
        return None

    bridge = appliances.get(bridge_id)
    return bridge if isinstance(bridge, dict) else None


AlexaEntityData = dict[str, list["AlexaCapabilityState"]]

# namespace, name, and the capability instance (None when the sample has none).
SampleKey = tuple[str | None, str | None, str | None]
# When a sample was last observed: monotonic seconds, then the poll that saw it.
SampleObservation = tuple[float, int]
ObservedSample = tuple["AlexaCapabilityState", SampleObservation]
LightBrightnessObservations = dict[tuple[bool, bool, int], ObservedSample]
LightColorObservations = dict[tuple[str, bool, int], ObservedSample]
_LightObservationSource = TypeVar("_LightObservationSource", bool, str)


class AlexaEntity(TypedDict):
    """Class for Alexaentity."""

    id: str
    appliance_id: str
    name: str
    is_hue_v1: bool


class AlexaLightEntity(AlexaEntity):
    """Class for AlexaLightEntity."""

    brightness: bool
    color: bool
    color_temperature: bool


class AlexaTemperatureEntity(TypedDict, total=False):
    device_serial: str
    is_aiaqm: bool


class AlexaAirQualityEntity(AlexaEntity):
    """Class for AlexaAirQualityEntity."""

    device_serial: str


class AlexaAIAQMEntity(AlexaEntity):
    """Entity-backed "device" representing an Amazon Indoor Air Quality Monitor."""

    device_serial: str
    sensors: list[dict[str, str]]
    led_indicator_instance: str | None


class AlexaBinaryEntity(AlexaEntity):
    """Class for AlexaBinaryEntity."""

    battery_level: bool


class AlexaEntities(TypedDict):
    """Class for Alexa Entities."""

    light: list[AlexaLightEntity]
    guard: list[AlexaEntity]
    temperature: list[AlexaTemperatureEntity]
    air_quality: list[AlexaAirQualityEntity]
    aiaqm: list[AlexaAIAQMEntity]
    binary_sensor: list[AlexaBinaryEntity]
    smart_switch: list[AlexaEntity]


class AlexaCapabilityState(TypedDict, total=False):
    """Class for AlexaCapabilityState."""

    name: str
    namespace: str
    value: int | float | str | dict[str, Any]
    instance: str
    timeOfSample: str
    uncertaintyInMilliseconds: int


def parse_alexa_entities(
    network_details: list[dict[str, Any]] | None,
    debug: bool = False,
    *,
    extended_entity_discovery: bool = False,
) -> AlexaEntities:
    # pylint: disable=too-many-locals
    """Turn the network details into a list of useful entities with the important details extracted."""
    temperature_sensors: list[AlexaTemperatureEntity] = []
    air_quality_sensors: list[AlexaAirQualityEntity] = []
    aiaqm_entities: list[AlexaAIAQMEntity] = []
    contact_sensors: list[AlexaBinaryEntity] = []
    switches: list[AlexaEntity] = []
    guards: list[AlexaEntity] = []
    lights: list[AlexaLightEntity] = []

    function_name = "parse_alexa_entities()"

    if not network_details:
        return {
            "light": lights,
            "guard": guards,
            "temperature": temperature_sensors,
            "air_quality": air_quality_sensors,
            "aiaqm": aiaqm_entities,
            "binary_sensor": contact_sensors,
            "smart_switch": switches,
        }

    network_dict: dict[str, dict[str, Any]] = {}
    if debug:
        _LOGGER.debug("Processing network_details")

    # Build an applianceId → appliance map first so bridged devices
    # can resolve their bridge regardless of list ordering.
    for appliance in network_details:
        appliance_id = appliance.get("applianceId")
        if appliance_id:
            network_dict[appliance_id] = appliance

    for appliance in network_details:
        device_bridge = get_device_bridge(appliance, network_dict)

        bridge_label = (
            device_bridge.get("friendlyName") or device_bridge.get("manufacturerName")
            if device_bridge
            else None
        )

        appliance_id = str(appliance.get("applianceId", ""))

        # Only log a bridge check when:
        # - we found a bridge, OR
        # - ADV debug is enabled AND the appliance looks like a bridge candidate
        if bridge_label is not None or (debug and "#" in appliance_id):
            _LOGGER.debug(
                "%s: Checking device bridge: %s",
                appliance.get("friendlyName"),
                bridge_label or "<none>",
            )

        # ADV-only: only log resolution for cases where it might apply
        if debug and "#" in appliance_id:
            bridge_id = device_bridge.get("applianceId") if device_bridge else None
            _LOGGER.debug(
                "[%s] [ADV] Matter bridge resolution: appliance=%s → bridge=%s (connectedVia=%s, bridge=%s)",
                function_name,
                appliance_id,
                bridge_id,
                appliance.get("connectedVia"),
                bridge_label,
            )

        if is_known_ha_bridge(device_bridge):
            if debug:
                _LOGGER.debug(
                    '[%s] [ADV] Skipping bridged Matter device "%s" (%s) via known bridge: %s (%s)',
                    function_name,
                    appliance.get("friendlyName"),
                    appliance.get("applianceId"),
                    bridge_label,
                    device_bridge.get("applianceId") if device_bridge else None,
                )
            else:
                _LOGGER.debug(
                    'Skipping bridged Matter device "%s" via known bridge "%s"',
                    appliance.get("friendlyName"),
                    bridge_label or "<unknown>",
                )
            continue

        processed_appliance: AlexaEntity = {
            "id": appliance["entityId"],
            "appliance_id": appliance["applianceId"],
            "name": get_friendliest_name(appliance),
            "is_hue_v1": is_hue_v1(appliance),
        }

        if is_alexa_guard(appliance):
            _LOGGER.debug("Added Alexa Guard: %s", processed_appliance["name"])
            guards.append(processed_appliance)

        elif is_temperature_sensor(appliance):
            # Native temperature sensors predate extended discovery. Skill
            # endpoints must opt in, even when is_local() accepts their brand.
            if not extended_entity_discovery and (
                is_skill(appliance)
                or appliance_id.startswith("SKILL_")
                or not is_local(appliance, allow_third_party=False)
            ):
                continue
            if debug:
                _LOGGER.debug(
                    "Added temperature sensor: %s", processed_appliance["name"]
                )
            serial = get_device_serial(appliance)
            temp_entity: AlexaTemperatureEntity = {
                **processed_appliance,
                "device_serial": serial if serial else appliance["entityId"],
            }
            temperature_sensors.append(temp_entity)

        elif is_air_quality_sensor(appliance):
            if debug:
                _LOGGER.debug("Added AIAQM sensor: %s", processed_appliance["name"])

            serial = get_device_serial(appliance)
            device_serial = serial if serial else appliance["entityId"]

            # Build a list of sub-sensors we can read via AlexaAPI.get_entity_state.
            # AIAQM metrics are exposed via Alexa.RangeController(rangeValue) with an
            # instance per metric. Some accounts/devices use numeric instances, so
            # we derive the sensor type from the friendlyName assetId/text.
            sensors: list[dict[str, str]] = []
            for cap in appliance.get("capabilities", []):
                if cap.get("interfaceName") != "Alexa.RangeController":
                    continue

                # Must support numeric rangeValue to be a sensor.
                supported = safe_get(cap, ["properties", "supported"], [])
                if not isinstance(supported, list) or not any(
                    isinstance(p, dict) and p.get("name") == "rangeValue"
                    for p in supported
                ):
                    continue

                instance = cap.get("instance")
                if instance is None or instance == "":
                    continue
                if not isinstance(instance, str):
                    if isinstance(instance, (int, float)):
                        instance = str(instance)
                    else:
                        continue

                unit = safe_get(cap, ["configuration", "unitOfMeasure"], "") or ""

                resources = (
                    cap.get("resources", {})
                    if isinstance(cap.get("resources"), dict)
                    else {}
                )
                friendly = (
                    resources.get("friendlyNames", [])
                    if isinstance(resources.get("friendlyNames"), list)
                    else []
                )

                sensor_type: str | None = None
                for entry in friendly:
                    if not isinstance(entry, dict):
                        continue
                    value_obj = entry.get("value")
                    asset_id = None
                    if isinstance(value_obj, dict):
                        asset_id = value_obj.get("assetId")
                    else:
                        asset_id = entry.get("assetId")

                    # Only treat Alexa.AirQuality assetIds as real AIAQM sensors.
                    # Preserve existing asset-based sensor types and unique IDs.
                    if isinstance(asset_id, str) and asset_id.startswith(
                        "Alexa.AirQuality."
                    ):
                        sensor_type = asset_id
                        break

                # PM10 is advertised by a text resource rather than an assetId.
                # Match the metric, never the numeric instance (which can vary).
                if not sensor_type and any(
                    isinstance(entry, dict)
                    and isinstance(entry.get("value"), dict)
                    and isinstance(entry["value"].get("text"), str)
                    and entry["value"]["text"].strip().casefold()
                    == "particulate matter pm10"
                    for entry in friendly
                ):
                    properties = cap.get("properties") or {}
                    if (
                        properties.get("retrievable") is True
                        and properties.get("readOnly") is True
                    ):
                        sensor_type = "Alexa.AirQuality.ParticulateMatterPM10"
                        unit = "Alexa.Unit.Density.MicroGramsPerCubicMeter"

                if not sensor_type:
                    continue
                sensors.append(
                    {
                        "sensorType": str(sensor_type),
                        "instance": instance,
                        "unit": str(unit),
                    }
                )

            # Always register the AIAQM device (even if no sub-sensors are exposed).
            aiaqm_entity: AlexaAIAQMEntity = {
                **processed_appliance,
                "device_serial": device_serial,
                "sensors": sensors,
                "led_indicator_instance": get_led_indicator_instance(appliance),
            }
            aiaqm_entities.append(aiaqm_entity)

            # Backwards compatibility: also expose as air_quality for existing paths.
            aq_entity: AlexaAirQualityEntity = {
                **processed_appliance,
                "device_serial": device_serial,
            }
            air_quality_sensors.append(aq_entity)

            # AIAQM also has temperature; ensure it gets created and grouped with AIAQM.
            temp_entity: AlexaTemperatureEntity = {
                **processed_appliance,
                "device_serial": device_serial,
                "is_aiaqm": True,
            }
            temperature_sensors.append(temp_entity)
        elif is_switch(appliance):
            if debug:
                _LOGGER.debug("Added switch: %s", processed_appliance["name"])
            switches.append(processed_appliance)

        elif is_light(appliance):
            if debug:
                _LOGGER.debug("Added light %s", processed_appliance["name"])
            processed_appliance["brightness"] = has_capability(
                appliance, "Alexa.BrightnessController", "brightness"
            )
            processed_appliance["color"] = has_capability(
                appliance, "Alexa.ColorController", "color"
            )
            processed_appliance["color_temperature"] = has_capability(
                appliance,
                "Alexa.ColorTemperatureController",
                "colorTemperatureInKelvin",
            )
            light_entity: AlexaLightEntity = {
                **processed_appliance,
                "brightness": processed_appliance["brightness"],
                "color": processed_appliance["color"],
                "color_temperature": processed_appliance["color_temperature"],
            }
            lights.append(light_entity)

        elif is_contact_sensor(appliance):
            if debug:
                _LOGGER.debug("Added contact sensor: %s", processed_appliance["name"])
            processed_appliance["battery_level"] = has_capability(
                appliance, "Alexa.BatteryLevelSensor", "batteryLevel"
            )
            binary_entity: AlexaBinaryEntity = {
                **processed_appliance,
                "battery_level": processed_appliance["battery_level"],
            }
            contact_sensors.append(binary_entity)

        else:
            if debug:
                _LOGGER.debug("Unsupported entity: %s", processed_appliance["name"])

    return {
        "light": lights,
        "guard": guards,
        "temperature": temperature_sensors,
        "air_quality": air_quality_sensors,
        "aiaqm": aiaqm_entities,
        "binary_sensor": contact_sensors,
        "smart_switch": switches,
    }


def _log_backend_poll_failure(login: AlexaLogin, backend: str, err: Exception) -> None:
    """Log structured failure details without exception text or traceback."""
    local, separator, domain = login.email.partition("@")
    account = (
        hide_email(login.email)
        if separator and len(local) > 2 and len(domain) > 2
        else "<redacted>"
    )
    if isinstance(err, TimeoutError):
        detail = f"read exceeded the {_LEGACY_MIXED_POLL_TIMEOUT:g}s polling budget"
    elif err.__cause__ is not None:
        detail = f"connection failed ({type(err.__cause__).__name__})"
    else:
        detail = "connection failed"
    _LOGGER.debug(
        "%s state poll failed for %s: %s (%s)",
        backend,
        account,
        type(err).__name__,
        detail,
    )


async def get_entity_data(
    login_obj: AlexaLogin,
    entity_ids: list[str],
    *,
    endpoints: list[dict[str, Any]] | None = None,
    previous: AlexaEntityData | None = None,
    graphql_light_ids: set[str] | None = None,
) -> AlexaEntityData:
    """Get and process the entity data into a more usable format."""
    state_gql = getattr(AlexaAPI, "get_entity_state_gql", None)
    mapped_ids = {row["legacyAppliance"]["entityId"] for row in (endpoints or [])}
    graphql_ids = [entity_id for entity_id in entity_ids if entity_id in mapped_ids]
    if not graphql_ids or not callable(state_gql):
        legacy = await _get_legacy_entity_data(login_obj, entity_ids)
        return merge_entity_samples(entity_ids, previous, legacy)

    legacy_ids = [entity_id for entity_id in entity_ids if entity_id not in mapped_ids]

    async def poll_graphql() -> AlexaEntityData | None:
        try:
            return await state_gql(login_obj, graphql_ids, endpoints=endpoints)
        except AlexapyConnectionError as err:
            _log_backend_poll_failure(login_obj, "GraphQL", err)
            return None

    async def poll_legacy() -> AlexaEntityData | None:
        try:
            # Match the GraphQL budget so a blocked Phoenix read cannot hold up
            # the first-refresh deadline or discard its GraphQL results.
            async with asyncio.timeout(_LEGACY_MIXED_POLL_TIMEOUT):
                return await _get_legacy_entity_data(login_obj, legacy_ids)
        except (TimeoutError, AlexapyConnectionError) as err:
            _log_backend_poll_failure(login_obj, "Phoenix", err)
            return None

    graphql, legacy = await asyncio.gather(poll_graphql(), poll_legacy())
    # Light retention validates each raw reading before choosing between duplicates.
    light_ids = mapped_ids.intersection(graphql_light_ids or ())
    return {
        **merge_entity_samples(
            (entity_id for entity_id in graphql_ids if entity_id not in light_ids),
            previous,
            graphql,
        ),
        **{
            entity_id: graphql[entity_id]
            for entity_id in graphql_ids
            if entity_id in light_ids and graphql and entity_id in graphql
        },
        **merge_entity_samples(legacy_ids, previous, legacy),
    }


_POLLING_ERROR_NAMESPACE = "__alexa_media_polling_error__"
# Observation key, not a sample: the latest poll that read an endpoint.
_LAST_READ_KEY = (_POLLING_ERROR_NAMESPACE, "last_read", None)
_HARD_ERROR_CODES = (
    "ENDPOINT_UNREACHABLE",
    "NO_SUCH_ENDPOINT",
    "DEVICE_DELETED",
    "DEVICE_OFFLINE",
    "UNREACHABLE",
)


def _is_polling_error(state: AlexaCapabilityState) -> bool:
    """Return True if a state entry is a synthesized polling error."""
    return state.get("namespace") == _POLLING_ERROR_NAMESPACE


def merge_entity_samples(
    entity_ids: Iterable[str],
    previous: AlexaEntityData | None,
    current: AlexaEntityData | None,
) -> AlexaEntityData:
    """Keep omitted samples and prefer the newest known sample per capability."""
    merged, _observed = retain_entity_samples(
        entity_ids,
        previous,
        None,
        current,
        poll_sequence=1,
        now=0.0,
        ttl=None,
    )
    return merged


def capability_sample_key(state: AlexaCapabilityState) -> SampleKey:
    """Identify one capability property, keeping the instance for multi-metric."""
    instance = state.get("instance")
    return (
        state.get("namespace"),
        state.get("name"),
        str(instance) if instance is not None else None,
    )


def _sample_rival(
    retained: dict[SampleKey, AlexaCapabilityState], key: SampleKey
) -> SampleKey | None:
    """Find the same property recorded under the other instance form.

    A capability that gains or loses its instance between polls would otherwise
    be retained twice, and a reader that passes no instance would keep returning
    the first (older) entry. Only an untagged sample is a rival, so the distinct
    instances of a multi-metric sensor are left alone.
    """
    namespace, name, instance = key
    if instance is None:
        for candidate in retained:
            if candidate[0] == namespace and candidate[1] == name:
                return candidate
        return None
    untagged = (namespace, name, None)
    return untagged if untagged in retained else None


def newest_sample(
    previous_state: AlexaCapabilityState,
    previous_seen: SampleObservation,
    current_state: AlexaCapabilityState,
    current_seen: SampleObservation,
) -> AlexaCapabilityState:
    """Pick the sample that describes the most recent observation.

    The sample's own timeOfSample is authoritative when both sides carry one,
    because a capability can report an older reading with a newer fetch. Without
    a comparable timestamp the poll sequence decides, so a slow response cannot
    overwrite a capability a later poll already published.
    """
    previous_time = capability_sample_time(previous_state)
    current_time = capability_sample_time(current_state)
    if previous_time and current_time and previous_time != current_time:
        return previous_state if previous_time > current_time else current_state
    if previous_seen[1] > current_seen[1]:
        return previous_state
    return current_state


def _retain_light_observation(
    observations: dict[tuple[_LightObservationSource, bool, int], ObservedSample],
    source: _LightObservationSource,
    state: AlexaCapabilityState,
    seen: SampleObservation,
) -> None:
    """Keep alternatives that can outlive a higher-ranked observation."""
    sampled_at = capability_sample_time(state)
    group = (source, sampled_at is not None)
    rank = (sampled_at, seen[1])
    dominated = []
    for key, (prior, prior_seen) in observations.items():
        if key[:2] != group:
            continue
        prior_rank = (capability_sample_time(prior), prior_seen[1])
        if prior_seen[0] >= seen[0] and prior_rank > rank:
            return
        if seen[0] >= prior_seen[0] and rank >= prior_rank:
            dominated.append(key)
    for key in dominated:
        del observations[key]
    observations[(*group, seen[1])] = (state, seen)


def retain_entity_samples(
    entity_ids: Iterable[str],
    previous: AlexaEntityData | None,
    previously_seen: dict[tuple[str, SampleKey], SampleObservation] | None,
    current: AlexaEntityData | None,
    *,
    poll_sequence: int,
    now: float,
    ttl: timedelta | None,
    graphql_light_ids: Collection[str] = (),
    light_brightness_observations: dict[str, LightBrightnessObservations] | None = None,
    graphql_light_color_properties: dict[str, set[str]] | None = None,
    light_color_observations: dict[str, LightColorObservations] | None = None,
) -> tuple[AlexaEntityData, dict[tuple[str, SampleKey], SampleObservation]]:
    """Merge retained and current samples, expiring stale retention when asked.

    A poll that omits a capability must not blank a sensor, and a failed poll
    must keep the last reading, so omitted samples are retained. Retention is
    bounded by how long the sample has gone unobserved: timeOfSample does not
    move while a reading is unchanged, so it cannot tell a stable room from a
    device that stopped reporting. ``ttl`` of None keeps everything, which is
    what the callers without observation history need.
    """
    previous = previous or {}
    current = current or {}
    previously_seen = previously_seen or {}
    previous_seen = seen_now = (now, poll_sequence)
    merged = {}
    observed: dict[tuple[str, SampleKey], SampleObservation] = {}
    brightness_observations = {}
    color_observations = {}
    for entity_id in entity_ids:
        is_graphql_light = entity_id in graphql_light_ids
        current_states = current.get(entity_id, [])
        if is_graphql_light:
            current_states = [
                state for state in current_states if _valid_graphql_light_sample(state)
            ]
        has_usable_current = any(not _is_polling_error(s) for s in current_states)
        retained = {}
        for state in previous.get(entity_id, []):
            if is_graphql_light and not _valid_graphql_light_sample(state):
                continue
            key = capability_sample_key(state)
            seen = previously_seen.get((entity_id, key))
            if seen is None:
                if ttl is not None:
                    continue
                seen = previous_seen
            elif ttl is not None and seen_now[0] - seen[0] > ttl.total_seconds():
                continue
            # A later poll's error outlives the reply of an older, slower one.
            if (
                has_usable_current
                and _is_polling_error(state)
                and seen[1] <= poll_sequence
            ):
                continue
            retained[key] = state
            observed[(entity_id, key)] = seen

        # A later poll already read this endpoint, so an error from this older
        # reply is out of date. This is recorded apart from the samples: one
        # may keep an earlier poll's sequence, or have expired.
        last_read = previously_seen.get((entity_id, _LAST_READ_KEY))
        superseded = last_read is not None and last_read[1] > poll_sequence
        if has_usable_current and not superseded:
            last_read = seen_now
        if last_read is not None:
            observed[(entity_id, _LAST_READ_KEY)] = last_read
        for state in current_states:
            if superseded and _is_polling_error(state):
                continue
            key = capability_sample_key(state)
            existing = key if key in retained else _sample_rival(retained, key)
            if (
                _is_polling_error(state)
                and state.get("error") not in _HARD_ERROR_CODES
                and existing is not None
                and _is_polling_error(retained[existing])
                and retained[existing].get("error") in _HARD_ERROR_CODES
            ):
                continue
            if existing is not None and (
                newest_sample(
                    retained[existing], observed[(entity_id, existing)], state, seen_now
                )
                is not state
            ):
                continue
            if existing is not None and existing != key:
                del retained[existing]
                observed.pop((entity_id, existing), None)
            retained[key] = state
            observed[(entity_id, key)] = seen_now

        if is_graphql_light:
            if light_brightness_observations is not None:
                brightness = {
                    key: observation
                    for key, observation in light_brightness_observations.get(
                        entity_id, {}
                    ).items()
                    if ttl is None or now - observation[1][0] <= ttl.total_seconds()
                }
                for state in current_states:
                    nested = (
                        state.get("namespace") == "Alexa.ColorController"
                        and state.get("name") == "color"
                    )
                    dedicated = (
                        state.get("namespace") == "Alexa.BrightnessController"
                        and state.get("name") == "brightness"
                    )
                    if not (
                        (nested and nested_color_brightness(state) is not None)
                        or dedicated
                    ):
                        continue
                    _retain_light_observation(brightness, nested, state, seen_now)
                if brightness:
                    brightness_observations[entity_id] = brightness
            # A retained sample from the previous mode must not win mode selection.
            color = ("Alexa.ColorController", "color", None)
            temperature = (
                "Alexa.ColorTemperatureController",
                "colorTemperatureInKelvin",
                None,
            )
            color_key = color if color in retained else _sample_rival(retained, color)
            temp_key = (
                temperature
                if temperature in retained
                else _sample_rival(retained, temperature)
            )
            if (
                light_color_observations is not None
                or graphql_light_color_properties is not None
            ):
                supported = (
                    graphql_light_color_properties.get(entity_id, set())
                    if graphql_light_color_properties is not None
                    else {"color", "colorTemperatureInKelvin"}
                )
                modes = {
                    key: candidate
                    for key, candidate in (light_color_observations or {})
                    .get(entity_id, {})
                    .items()
                    if key[0] in supported
                    and (ttl is None or now - candidate[1][0] <= ttl.total_seconds())
                }
                for state in current_states:
                    if not is_light_color_sample(state):
                        continue
                    name = state["name"]
                    if name not in supported:
                        continue
                    _retain_light_observation(modes, name, state, seen_now)
                if modes:
                    color_observations[entity_id] = modes
                for key in tuple(retained):
                    if key[:2] in (color[:2], temperature[:2]):
                        del retained[key]
                        del observed[(entity_id, key)]
                for state, seen in preferred_colors(modes.values()):
                    key = capability_sample_key(state)
                    retained[key] = state
                    observed[(entity_id, key)] = seen
            elif color_key is not None and temp_key is not None:
                color_seen = observed[(entity_id, color_key)]
                temp_seen = observed[(entity_id, temp_key)]
                color_state, temp_state = retained[color_key], retained[temp_key]
                color_time = capability_sample_time(color_state)
                temp_time = capability_sample_time(temp_state)
                if color_seen != temp_seen or (
                    color_time and temp_time and color_time != temp_time
                ):
                    winner = newest_sample(
                        color_state, color_seen, temp_state, temp_seen
                    )
                    stale = temp_key if winner is color_state else color_key
                    del retained[stale]
                    del observed[(entity_id, stale)]
        if retained:
            merged[entity_id] = list(retained.values())
    if light_brightness_observations is not None:
        light_brightness_observations.clear()
        light_brightness_observations.update(brightness_observations)
    if light_color_observations is not None:
        light_color_observations.clear()
        light_color_observations.update(color_observations)
    return merged, observed


def is_light_color_sample(state: AlexaCapabilityState) -> bool:
    """Identify usable HS or color-temperature properties."""
    value = state.get("value")
    property_key = (state.get("namespace"), state.get("name"))
    if property_key == ("Alexa.ColorController", "color"):
        return isinstance(value, dict) and all(
            type(value.get(name)) in (int, float) and 0 <= value[name] <= limit
            for name, limit in (("hue", 360), ("saturation", 1))
        )
    if property_key == ("Alexa.ColorTemperatureController", "colorTemperatureInKelvin"):
        return type(value) in (int, float) and 0 < value < float("inf")
    return False


def preferred_colors(candidates: Iterable[ObservedSample]) -> list[ObservedSample]:
    """Choose color using independent timestamp and poll-sequence ordering."""
    dated = []
    undated = []
    candidates = list(candidates)
    for sample, seen in candidates:
        sampled_at = capability_sample_time(sample)
        rank = (seen[1], sample["name"] == "color")
        if sampled_at is None:
            undated.append((rank, (sample, seen)))
        else:
            dated.append(((sampled_at, *rank), (sample, seen)))
    newest_dated = max(dated, key=lambda item: item[0], default=None)
    newest_undated = max(undated, key=lambda item: item[0], default=None)
    if newest_dated is not None and (
        newest_undated is None or newest_dated[0][1:] >= newest_undated[0]
    ):
        winner = newest_dated[1]
    elif newest_undated is not None:
        winner = newest_undated[1]
    else:
        return []
    sample, seen = winner
    sample_at = capability_sample_time(sample)
    # Preserve both properties when the same poll provides no evidence of a transition.
    for other, other_seen in candidates:
        if other["name"] == sample["name"] or other_seen != seen:
            continue
        other_at = capability_sample_time(other)
        if sample_at is None or other_at is None or sample_at == other_at:
            return [winner, (other, other_seen)]
    return [winner]


def valid_alexa_brightness(value: Any) -> bool:
    """Validate a dedicated device brightness in the 0–100 range."""
    return type(value) in (int, float) and 0 <= value <= 100


def _valid_graphql_light_sample(state: AlexaCapabilityState) -> bool:
    """Keep invalid dedicated brightness from replacing retained readback."""
    return (
        state.get("namespace") != "Alexa.BrightnessController"
        or state.get("name") != "brightness"
        or valid_alexa_brightness(state.get("value"))
    )


def nested_color_brightness(state: AlexaCapabilityState) -> float | None:
    """Read the original unit-range brightness carried by a color property."""
    color = state.get("value")
    value = color.get("brightness") if isinstance(color, dict) else None
    return value if type(value) in (int, float) and 0 <= value <= 1 else None


def capability_sample_time(state: AlexaCapabilityState) -> datetime | None:
    """Parse a comparable timestamp without changing the original sample."""
    value = state.get("timeOfSample")
    if not isinstance(value, str):
        return None
    try:
        sample_time = datetime.fromisoformat(value)
    except ValueError:
        return None
    return sample_time if sample_time.tzinfo is not None else None


async def _get_legacy_entity_data(
    login_obj: AlexaLogin, entity_ids: list[str]
) -> AlexaEntityData:
    """Read the legacy string-encoded capability states."""
    entities: AlexaEntityData = {}
    if entity_ids:
        raw = await AlexaAPI.get_entity_state(login_obj, entity_ids=entity_ids)
        if isinstance(raw, dict):
            device_states = raw.get("deviceStates") or []
            for device_state in device_states:
                if not isinstance(device_state, dict):
                    continue
                entity_id = safe_get(device_state, ["entity", "entityId"])
                if entity_id:
                    entities.setdefault(entity_id, [])
                    if device_state.get("error"):
                        entities[entity_id].append(
                            {
                                "namespace": _POLLING_ERROR_NAMESPACE,
                                "error": device_state.get("error"),
                            }
                        )
                    cap_states = device_state.get("capabilityStates") or []
                    for cap_state in cap_states:
                        try:
                            parsed = json.loads(cap_state)
                            if isinstance(parsed, dict):
                                entities[entity_id].append(parsed)
                            else:
                                _LOGGER.debug(
                                    "Ignoring non-dict capability state for %s: %s",
                                    entity_id,
                                    type(parsed).__name__,
                                )
                        except (json.JSONDecodeError, TypeError) as err:
                            _LOGGER.debug(
                                "Failed to parse capability state for %s: %s",
                                entity_id,
                                err,
                            )

            for err in raw.get("errors") or []:
                if not isinstance(err, dict):
                    continue
                entity_id = safe_get(err, ["entity", "entityId"])
                has_usable_caps = any(
                    not _is_polling_error(s) for s in entities.get(entity_id, [])
                )
                if entity_id and not has_usable_caps:
                    code = err.get("code") or "ENDPOINT_UNREACHABLE"
                    if code in _HARD_ERROR_CODES:
                        entities.setdefault(entity_id, []).append(
                            {
                                "namespace": _POLLING_ERROR_NAMESPACE,
                                "error": code,
                            }
                        )
    return entities


def parse_availability_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str
) -> bool:
    """Get the availability of an entity from the coordinator data."""
    if not coordinator.last_update_success:
        return False
    if not coordinator.data:
        return False
    if entity_id not in coordinator.data:
        return True

    cap_states = coordinator.data[entity_id]
    if not cap_states:
        return False

    for cap_state in cap_states:
        if (
            cap_state.get("namespace") == "Alexa.EndpointHealth"
            and cap_state.get("name") == "connectivity"
        ):
            val = cap_state.get("value")
            if isinstance(val, dict):
                val = val.get("value")
            if str(val).upper() in ("UNREACHABLE", "OFFLINE", "DOWN"):
                return False
        if cap_state.get("error") in _HARD_ERROR_CODES:
            return False

    return True


def sensor_polling_endpoints(
    rows: list[dict[str, Any]],
    alexa_entities: dict,
    *,
    include_controls: bool = False,
) -> list[dict[str, Any]]:
    """Keep explicit mappings for entities supported by GraphQL polling."""
    kinds = {"temperature", "air_quality", "aiaqm"}
    if include_controls:
        kinds.update(("light", "smart_switch"))
    sensor_ids = set()
    other_ids = set()
    for kind, entities in alexa_entities.items():
        ids = sensor_ids if kind in kinds else other_ids
        ids.update(entity.get("id") for entity in entities)
    sensor_ids.difference_update(other_ids)
    return [
        {"id": row["id"], "legacyAppliance": {"entityId": legacy["entityId"]}}
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row["id"]
        and isinstance(legacy := row.get("legacyAppliance"), dict)
        and isinstance(legacy.get("entityId"), str)
        and legacy["entityId"] in sensor_ids
    ]


def parse_temperature_from_coordinator(
    coordinator: DataUpdateCoordinator,
    entity_id: str,
    debug: bool = False,
) -> dict[str, Any] | None:
    """Get the temperature of an entity from the coordinator data."""
    temperature = parse_value_from_coordinator(
        coordinator,
        entity_id,
        "Alexa.TemperatureSensor",
        "temperature",
        debug=debug,
    )
    if debug:
        _LOGGER.debug("parse_temperature_from_coordinator: %s", temperature)
    return temperature


def parse_air_quality_from_coordinator(
    coordinator: DataUpdateCoordinator,
    entity_id: str,
    instance_id: str,
    debug: bool = False,
) -> int | float | str | None:
    """Get the air quality of an entity from the coordinator data."""
    value = parse_value_from_coordinator(
        coordinator,
        entity_id,
        "Alexa.RangeController",
        "rangeValue",
        instance=instance_id,
        debug=debug,
    )
    return value


def parse_brightness_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str, since: datetime | None
) -> int | None:
    """Get the brightness in the range 0-100."""
    return parse_value_from_coordinator(
        coordinator,
        entity_id,
        "Alexa.BrightnessController",
        "brightness",
        since=since,
    )


def parse_color_temp_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str, since: datetime | None
) -> int | None:
    """Get the color temperature in kelvin."""
    return parse_value_from_coordinator(
        coordinator,
        entity_id,
        "Alexa.ColorTemperatureController",
        "colorTemperatureInKelvin",
        since=since,
    )


def parse_color_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str, since: datetime | None
) -> tuple[float, float, float] | None:
    """Get the color as a tuple of (hue, saturation, brightness)."""
    value = parse_value_from_coordinator(
        coordinator, entity_id, "Alexa.ColorController", "color", since
    )
    if value is not None:
        hue = value.get("hue", 0)
        saturation = value.get("saturation", 0)
        return hue, saturation, 1
    return None


def parse_power_from_coordinator(
    coordinator: DataUpdateCoordinator,
    entity_id: str,
    since: datetime | None,
    *,
    retained_before: float | None = None,
) -> str | None:
    """Get the power state of the entity."""
    power = parse_value_from_coordinator(
        coordinator,
        entity_id,
        "Alexa.PowerController",
        "powerState",
        since=since,
        retained_before=retained_before,
    )
    if isinstance(power, bool):
        return "ON" if power else "OFF"
    return power


def parse_guard_state_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str
) -> str | None:
    """Get the guard state from the coordinator data."""
    return parse_value_from_coordinator(
        coordinator, entity_id, "Alexa.SecurityPanelController", "armState"
    )


def parse_detection_state_from_coordinator(
    coordinator: DataUpdateCoordinator, entity_id: str
) -> bool | None:
    """Get the detection state from the coordinator data."""
    return parse_value_from_coordinator(
        coordinator, entity_id, "Alexa.ContactSensor", "detectionState"
    )


def parse_value_from_coordinator(
    coordinator: DataUpdateCoordinator,
    entity_id: str,
    namespace: str,
    name: str,
    since: datetime | None = None,
    instance: str | None = None,
    *,
    debug: bool = False,
    retained_before: float | None = None,
) -> Any:
    """Parse out values from coordinator for Alexa Entities."""
    if coordinator.data and entity_id in coordinator.data:
        found_match = False
        for cap_state in coordinator.data[entity_id]:
            cap_instance = cap_state.get("instance")
            instance_match = instance is None or (
                cap_instance is not None and str(cap_instance) == str(instance)
            )
            if (
                cap_state.get("namespace") == namespace
                and cap_state.get("name") == name
                and instance_match
            ):
                found_match = True
                # The TTL allows a fresh read to report unchanged power, but
                # does not turn a retained pre-dispatch sample into a fresh read.
                if retained_before is not None and since is not None:
                    sampled_at = capability_sample_time(cap_state)
                    if sampled_at is not None and sampled_at < since:
                        observations = getattr(
                            coordinator, "entity_sample_observations", None
                        )
                        seen = (
                            observations.get(
                                (entity_id, capability_sample_key(cap_state))
                            )
                            if isinstance(observations, dict)
                            else None
                        )
                        if seen is None or seen[0] <= retained_before:
                            continue
                if is_cap_state_still_acceptable(cap_state, since):
                    return cap_state.get("value")
                if debug:
                    _LOGGER.debug(
                        "Coordinator data for %s (%s/%s instance=%s) is too old; checking other matches.",
                        entity_id,
                        namespace,
                        name,
                        instance,
                    )
                # Keep searching in case a newer matching cap_state exists later.
                continue
        if debug and found_match:
            _LOGGER.debug(
                "No acceptable coordinator data found for %s (%s/%s instance=%s).",
                entity_id,
                namespace,
                name,
                instance,
            )
    else:
        if debug:
            _LOGGER.debug(
                "Coordinator has no data yet for %s, %s, %s, %s",
                entity_id,
                namespace,
                name,
                instance,
            )
    return None


def is_cap_state_still_acceptable(
    cap_state: dict[str, Any], since: datetime | None
) -> bool:
    """Determine if a particular capability state is still usable given its age."""
    if since is None:
        return True

    # Don't protect requested state forever; after TTL fall back to coordinator
    # even if timeOfSample is missing/unparsable.
    if datetime.now(timezone.utc) - since > _REQUESTED_STATE_TTL:
        return True

    sample_time = capability_sample_time(cap_state)
    return sample_time is not None and sample_time >= since
