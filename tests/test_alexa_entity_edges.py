"""Edge-case tests for alexa_entity parsing, discovery and coordinator helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alexapy import AlexaAPI
import pytest

from custom_components.alexa_media import alexa_entity
from custom_components.alexa_media.alexa_entity import (
    _sample_time,
    control_refused,
    get_device_bridge,
    get_device_serial,
    get_entity_data,
    get_friendliest_name,
    get_led_indicator_instance,
    is_air_quality_sensor,
    is_alexa_guard,
    is_cap_state_still_acceptable,
    is_contact_sensor,
    is_known_ha_bridge,
    is_light,
    is_switch,
    is_temperature_sensor,
    parse_air_quality_from_coordinator,
    parse_alexa_entities,
    parse_brightness_from_coordinator,
    parse_color_from_coordinator,
    parse_color_temp_from_coordinator,
    parse_detection_state_from_coordinator,
    parse_guard_state_from_coordinator,
    parse_power_from_coordinator,
    parse_temperature_from_coordinator,
    parse_value_from_coordinator,
    retain_entity_samples,
)


def _cap(interface, prop=None, *, retrievable=True, proactively=False, **extra):
    properties = {
        "retrievable": retrievable,
        "proactivelyReported": proactively,
    }
    if prop is not None:
        properties["supported"] = [{"name": prop}]
    return {"interfaceName": interface, "properties": properties, **extra}


def _coordinator(states):
    return SimpleNamespace(data={"entity": states})


def _freeze_entity_clock(monkeypatch, now):
    """Freeze the datetime.now used by alexa_entity freshness checks."""

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(alexa_entity, "datetime", FixedDatetime)


# ---------------------------------------------------------------------------
# Discovery predicates
# ---------------------------------------------------------------------------


def test_known_ha_bridge_matter_hub_variants():
    def hub(driver_ns="AAA", driver_id="SonarCloudService", interfaces=()):
        return {
            "applianceTypes": ["HUB"],
            "driverIdentity": {"namespace": driver_ns, "identifier": driver_id},
            "capabilities": [{"interfaceName": name} for name in interfaces],
        }

    assert is_known_ha_bridge(hub(interfaces=("Alexa.Commissionable",)))
    assert is_known_ha_bridge(
        hub(interfaces=("Alexa.Matter.NodeOperationalCredentials.FabricManagement",))
    )
    assert not is_known_ha_bridge(hub(interfaces=("Alexa.PowerController",)))
    assert not is_known_ha_bridge(
        hub(
            driver_ns="OTHER",
            interfaces=("Alexa.Commissionable",),
        )
    )
    assert not is_known_ha_bridge(
        hub(
            driver_id="OtherService",
            interfaces=("Alexa.Commissionable",),
        )
    )
    assert not is_known_ha_bridge(
        {
            "applianceTypes": ["LIGHT"],
            "driverIdentity": {
                "namespace": "AAA",
                "identifier": "SonarCloudService",
            },
            "capabilities": [{"interfaceName": "Alexa.Commissionable"}],
        }
    )


def test_led_indicator_rejects_malformed_candidates_and_accepts_int_instance():
    assert get_led_indicator_instance({}) is None
    appliance = {
        "capabilities": [
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": ["not-a-dict"],
            },
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": {"retrievable": True, "readOnly": False},
            },
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": {"retrievable": False, "readOnly": False},
            },
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": {
                    "retrievable": True,
                    "readOnly": False,
                    "supported": [{"name": "toggleState"}],
                },
                "instance": True,
                "resources": {"friendlyNames": [{"value": {"text": "LED"}}]},
            },
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": {
                    "retrievable": True,
                    "readOnly": False,
                    "supported": [{"name": "toggleState"}],
                },
                "instance": "",
                "resources": {"friendlyNames": [{"value": {"text": "LED"}}]},
            },
            {
                "interfaceName": "Alexa.ToggleController",
                "properties": {
                    "retrievable": True,
                    "readOnly": False,
                    "supported": [{"name": "toggleState"}],
                },
                "instance": 17,
                "resources": {
                    "friendlyNames": [
                        {"value": {"text": "  LED  "}},
                    ]
                },
            },
        ]
    }
    assert get_led_indicator_instance(appliance) == "17"


def test_control_refused_variants():
    assert control_refused(None) is True
    assert control_refused("not a dict") is True
    assert control_refused({}) is False
    assert control_refused({"controlResponses": None}) is False
    assert control_refused({"controlResponses": "not a list"}) is True
    assert control_refused({"controlResponses": []}) is False
    assert control_refused({"controlResponses": [{"code": "SUCCESS"}]}) is False
    assert control_refused({"controlResponses": [{"code": "ERROR"}]}) is True
    assert control_refused({"controlResponses": ["not a dict"]}) is True


def test_guard_temperature_air_quality_and_light_predicates():
    guard = {
        "modelName": "REDROCK_GUARD_PANEL",
        "capabilities": [_cap("Alexa.SecurityPanelController", "armState")],
    }
    assert is_alexa_guard(guard) is True
    assert is_alexa_guard({"modelName": "OTHER", "capabilities": []}) is False

    temperature = {
        "connectedVia": "Echo",
        "friendlyDescription": "Temperature Sensor",
        "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
    }
    assert is_temperature_sensor(temperature) is True
    assert (
        is_temperature_sensor(
            {
                **temperature,
                "friendlyDescription": "Amazon Indoor Air Quality Monitor",
            }
        )
        is False
    )
    assert (
        is_temperature_sensor({"friendlyDescription": "x", "capabilities": []}) is False
    )

    air_quality = {
        "friendlyDescription": "Amazon Indoor Air Quality Monitor",
        "applianceTypes": ["AIR_QUALITY_MONITOR"],
        "capabilities": [_cap("Alexa.RangeController", "rangeValue")],
    }
    assert is_air_quality_sensor(air_quality) is True
    assert is_air_quality_sensor({"capabilities": []}) is False

    light = {
        "connectedVia": "Echo",
        "applianceTypes": ["LIGHT"],
        "capabilities": [_cap("Alexa.PowerController", "powerState")],
    }
    assert is_light(light) is True
    plug_light = {
        "connectedVia": "Echo",
        "applianceTypes": ["SMARTPLUG"],
        "customerDefinedDeviceType": "LIGHT",
        "capabilities": [_cap("Alexa.PowerController", "powerState")],
    }
    assert is_light(plug_light) is True
    assert (
        is_light(
            {"connectedVia": "Echo", "applianceTypes": ["SWITCH"], "capabilities": []}
        )
        is False
    )


def test_contact_sensor_and_switch_predicates():
    contact = {
        "connectedVia": "Echo",
        "applianceTypes": ["CONTACT_SENSOR"],
        "capabilities": [_cap("Alexa.ContactSensor", "detectionState")],
    }
    assert is_contact_sensor(contact) is True
    assert (
        is_contact_sensor(
            {"connectedVia": "Echo", "applianceTypes": [], "capabilities": []}
        )
        is False
    )

    switch = {
        "connectedVia": "Echo",
        "applianceTypes": ["SWITCH"],
        "capabilities": [_cap("Alexa.PowerController", "powerState")],
    }
    assert is_switch(switch) is True
    smart_plug = {
        "connectedVia": "Echo",
        "applianceTypes": ["SMARTPLUG"],
        "capabilities": [_cap("Alexa.PowerController", "powerState")],
    }
    assert is_switch(smart_plug) is True
    assert (
        is_switch(
            {
                **smart_plug,
                "customerDefinedDeviceType": "LIGHT",
            }
        )
        is False
    )
    assert (
        is_switch({"connectedVia": "Echo", "applianceTypes": [], "capabilities": []})
        is False
    )


def test_friendliest_name_serial_and_bridge_helpers():
    assert (
        get_friendliest_name(
            {"aliases": [{"friendlyName": ""}, {"friendlyName": "Alias"}]}
        )
        == "Alias"
    )
    assert get_friendliest_name({"friendlyName": "Fallback"}) == "Fallback"
    assert (
        get_device_serial(
            {
                "alexaDeviceIdentifierList": [
                    "not-a-dict",
                    {"dmsDeviceSerialNumber": "SERIAL"},
                ]
            }
        )
        == "SERIAL"
    )
    assert get_device_serial({}) is None

    bridge = {"applianceId": "AAA_SonarCloudService_BRIDGE", "friendlyName": "Bridge"}
    appliances = {bridge["applianceId"]: bridge}
    child = {"applianceId": "AAA_SonarCloudService_BRIDGE#child"}
    assert get_device_bridge(child, appliances) is bridge
    assert get_device_bridge({"applianceId": "no-hash"}, appliances) is None
    assert get_device_bridge({"applianceId": 123}, appliances) is None
    assert (
        get_device_bridge({"applianceId": "AAA_Other_BRIDGE#child"}, appliances) is None
    )
    assert (
        get_device_bridge(
            {"applianceId": "AAA_SonarCloudService_MISSING#child"}, appliances
        )
        is None
    )
    assert (
        get_device_bridge(
            {"applianceId": "AAA_SonarCloudService_BAD#child"},
            {"AAA_SonarCloudService_BAD": "not-a-dict"},
        )
        is None
    )


# ---------------------------------------------------------------------------
# parse_alexa_entities
# ---------------------------------------------------------------------------


def _aqm_appliance():
    """Return the indoor air quality monitor discovery entry."""
    return {
        "entityId": "aqm-entity",
        "applianceId": "aqm-appliance",
        "friendlyName": "AQM",
        "modelName": "AQM",
        "friendlyDescription": "Amazon Indoor Air Quality Monitor",
        "applianceTypes": ["AIR_QUALITY_MONITOR"],
        "capabilities": [
            _cap("Alexa.PowerController", "powerState"),
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {"supported": "bad"},
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "other"}],
                    "retrievable": True,
                },
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": None,
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": "",
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": {"unexpected": True},
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": 11.5,
                "resources": {"friendlyNames": "not-a-list"},
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": "1",
                "configuration": {"unitOfMeasure": "Alexa.Unit.Percent"},
                "resources": {
                    "friendlyNames": [
                        "not-a-dict",
                        {"value": "not-a-dict"},
                        {"assetId": "Alexa.AirQuality.Humidity"},
                    ]
                },
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                },
                "instance": "2",
                "resources": {
                    "friendlyNames": [{"value": {"text": "Particulate matter PM10"}}]
                },
            },
            {
                "interfaceName": "Alexa.RangeController",
                "properties": {
                    "supported": [{"name": "rangeValue"}],
                    "retrievable": True,
                    "readOnly": True,
                },
                "instance": "3",
                "resources": {
                    "friendlyNames": [{"value": {"text": "Particulate matter PM10"}}]
                },
            },
        ],
    }


def _discovery_appliances():
    return [
        {
            "entityId": "plain-entity",
            "applianceId": "plain-appliance",
            "friendlyName": "Mystery",
            "modelName": "UNKNOWN",
            "applianceTypes": [],
            "capabilities": [],
        },
        {
            "entityId": "guard-entity",
            "applianceId": "guard-appliance",
            "friendlyName": "Guard",
            "modelName": "REDROCK_GUARD_PANEL",
            "capabilities": [_cap("Alexa.SecurityPanelController", "armState")],
        },
        {
            "entityId": "temp-entity",
            "applianceId": "temp-appliance",
            "friendlyName": "Temp Device",
            "modelName": "TEMP",
            "connectedVia": "Echo",
            "friendlyDescription": "Temperature Sensor",
            "aliases": [{"friendlyName": "Hall Temp"}],
            "alexaDeviceIdentifierList": [{"dmsDeviceSerialNumber": "temp-serial"}],
            "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
        },
        {
            "entityId": "temp2-entity",
            "applianceId": "temp2-appliance",
            "friendlyName": "Temp Two",
            "modelName": "TEMP",
            "connectedVia": "Echo",
            "friendlyDescription": "Temperature Sensor",
            "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
        },
        _aqm_appliance(),
        {
            "entityId": "switch-entity",
            "applianceId": "switch-appliance",
            "friendlyName": "Switch",
            "modelName": "SWITCH",
            "connectedVia": "Echo",
            "applianceTypes": ["SWITCH"],
            "capabilities": [_cap("Alexa.PowerController", "powerState")],
        },
        {
            "entityId": "light-entity",
            "applianceId": "light-appliance",
            "friendlyName": "Light",
            "modelName": "LIGHT",
            "connectedVia": "Echo",
            "applianceTypes": ["LIGHT"],
            "capabilities": [
                _cap("Alexa.PowerController", "powerState"),
                _cap("Alexa.BrightnessController", "brightness"),
                _cap("Alexa.ColorController", "color"),
                _cap(
                    "Alexa.ColorTemperatureController",
                    "colorTemperatureInKelvin",
                ),
            ],
        },
        {
            "entityId": "contact-entity",
            "applianceId": "contact-appliance",
            "friendlyName": "Door",
            "modelName": "CONTACT",
            "connectedVia": "Echo",
            "applianceTypes": ["CONTACT_SENSOR"],
            "capabilities": [
                _cap("Alexa.ContactSensor", "detectionState"),
                _cap("Alexa.BatteryLevelSensor", "batteryLevel"),
            ],
        },
        {
            "entityId": "bridge-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE",
            "friendlyName": "HA Bridge",
            "modelName": "BRIDGE",
            "manufacturerName": "t0bst4r",
            "capabilities": [],
        },
        {
            "entityId": "child-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE#1",
            "friendlyName": "Bridged Child",
            "modelName": "CHILD",
            "connectedVia": "Echo",
            "friendlyDescription": "Temperature Sensor",
            "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
        },
        {
            "entityId": "bridge2-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE2",
            "modelName": "BRIDGE",
            "manufacturerName": "Matterbridge",
            "aliases": [{"friendlyName": "Matter Bridge"}],
            "capabilities": [],
        },
        {
            "entityId": "child2-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE2#1",
            "friendlyName": "Matter Child",
            "modelName": "CHILD",
            "connectedVia": "Echo",
            "friendlyDescription": "Temperature Sensor",
            "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
        },
        {
            "entityId": "orphan-entity",
            "applianceId": "AAA_SonarCloudService_MISSING#1",
            "friendlyName": "Orphan Child",
            "modelName": "CHILD",
            "capabilities": [],
        },
    ]


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize(
    ("driver_identity", "appliance_id", "connected_via"),
    [
        ({"namespace": "SKILL"}, "skill-temperature", None),
        ({}, "SKILL_temperature", None),
        ({"namespace": "SKILL"}, "SKILL_temperature", None),
        ({}, "third-party-temperature", None),
        ({"namespace": "SKILL"}, "skill-temperature", "Echo"),
        ({}, "SKILL_temperature", "Echo"),
    ],
)
def test_skill_temperature_respects_extended_discovery(
    extended, driver_identity, appliance_id, connected_via
):
    # The SmartLife gas sensor reported in discussion #3818 advertises
    # temperature despite being a skill-created smart-home endpoint.
    skill_sensor = {
        "entityId": "gas-sensor-entity",
        "applianceId": appliance_id,
        "friendlyName": "Gas sensor",
        "modelName": "Gas sensor",
        "manufacturerName": "SmartLife",
        "friendlyDescription": "Gas sensor",
        "driverIdentity": driver_identity,
        "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
    }
    if connected_via:
        skill_sensor["connectedVia"] = connected_via
    assert is_temperature_sensor(skill_sensor)
    # With connectedVia, the local-device check must pass independently of
    # the skill namespace and appliance ID guards.
    is_legacy_local = alexa_entity.is_local(skill_sensor, allow_third_party=False)
    assert is_legacy_local is bool(connected_via)
    parsed = parse_alexa_entities(
        [*_discovery_appliances(), skill_sensor],
        extended_entity_discovery=extended,
    )
    temperatures = {entity["id"]: entity for entity in parsed["temperature"]}
    assert {"temp-entity", "temp2-entity", "aqm-entity"} <= temperatures.keys()
    assert temperatures["aqm-entity"]["is_aiaqm"] is True
    assert ("gas-sensor-entity" in temperatures) == extended
    if extended:
        assert temperatures["gas-sensor-entity"]["device_serial"] == "gas-sensor-entity"


def test_parse_alexa_entities_covers_discovery_variants_with_debug():
    parsed = parse_alexa_entities(_discovery_appliances(), debug=True)

    assert [guard["name"] for guard in parsed["guard"]] == ["Guard"]
    temperatures = {item["appliance_id"]: item for item in parsed["temperature"]}
    assert set(temperatures) == {
        "temp-appliance",
        "temp2-appliance",
        "aqm-appliance",
    }
    assert temperatures["temp-appliance"]["name"] == "Hall Temp"
    assert temperatures["temp-appliance"]["device_serial"] == "temp-serial"
    assert temperatures["temp2-appliance"]["device_serial"] == "temp2-entity"
    assert temperatures["aqm-appliance"]["is_aiaqm"] is True
    assert temperatures["aqm-appliance"]["device_serial"] == "aqm-entity"

    assert len(parsed["aiaqm"]) == 1
    aqm = parsed["aiaqm"][0]
    assert aqm["device_serial"] == "aqm-entity"
    assert aqm["sensors"] == [
        {
            "sensorType": "Alexa.AirQuality.Humidity",
            "instance": "1",
            "unit": "Alexa.Unit.Percent",
        },
        {
            "sensorType": "Alexa.AirQuality.ParticulateMatterPM10",
            "instance": "3",
            "unit": "Alexa.Unit.Density.MicroGramsPerCubicMeter",
        },
    ]
    assert aqm["led_indicator_instance"] is None
    assert [item["device_serial"] for item in parsed["air_quality"]] == ["aqm-entity"]
    assert [item["name"] for item in parsed["smart_switch"]] == ["Switch"]
    assert parsed["light"] == [
        {
            "id": "light-entity",
            "appliance_id": "light-appliance",
            "name": "Light",
            "is_hue_v1": False,
            "brightness": True,
            "color": True,
            "color_temperature": True,
        }
    ]
    assert parsed["binary_sensor"] == [
        {
            "id": "contact-entity",
            "appliance_id": "contact-appliance",
            "name": "Door",
            "is_hue_v1": False,
            "battery_level": True,
        }
    ]
    all_ids = {item["id"] for entities in parsed.values() for item in entities}
    assert "bridge-entity" not in all_ids
    assert "bridge2-entity" not in all_ids
    assert "child-entity" not in all_ids
    assert "child2-entity" not in all_ids
    assert "orphan-entity" not in all_ids
    assert "plain-entity" not in all_ids


def test_parse_alexa_entities_debug_false_skips_known_bridge_and_empty_results():
    assert parse_alexa_entities(None) == {
        "light": [],
        "guard": [],
        "temperature": [],
        "air_quality": [],
        "aiaqm": [],
        "binary_sensor": [],
        "smart_switch": [],
    }
    assert parse_alexa_entities([]) == parse_alexa_entities(None)

    appliances = [
        {
            "entityId": "bridge-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE",
            "friendlyName": "HA Bridge",
            "modelName": "BRIDGE",
            "manufacturerName": "t0bst4r",
            "capabilities": [],
        },
        {
            "entityId": "child-entity",
            "applianceId": "AAA_SonarCloudService_BRIDGE#1",
            "friendlyName": "Bridged Child",
            "modelName": "CHILD",
            "connectedVia": "Echo",
            "friendlyDescription": "Temperature Sensor",
            "capabilities": [_cap("Alexa.TemperatureSensor", "temperature")],
        },
    ]
    parsed = parse_alexa_entities(appliances, debug=False)
    assert all(not entities for entities in parsed.values())


# ---------------------------------------------------------------------------
# Polling / retention helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_entity_data_legacy_fallback_when_graphql_unavailable(monkeypatch):
    reading = (
        '{"namespace": "Alexa.TemperatureSensor", "name": "temperature", "value": 21}'
    )
    legacy = AsyncMock(
        return_value={
            "deviceStates": [
                {
                    "entity": {"entityId": "temperature"},
                    "capabilityStates": [reading],
                }
            ]
        }
    )
    monkeypatch.setattr(AlexaAPI, "get_entity_state_gql", None, raising=False)
    monkeypatch.setattr(AlexaAPI, "get_entity_state", legacy)

    login = SimpleNamespace(email="user@example.com")
    result = await get_entity_data(
        login,
        ["temperature"],
        endpoints=[{"legacyAppliance": {"entityId": "temperature"}}],
        previous=None,
    )

    assert result == {
        "temperature": [
            {
                "namespace": "Alexa.TemperatureSensor",
                "name": "temperature",
                "value": 21,
            }
        ]
    }
    legacy.assert_awaited_once_with(login, entity_ids=["temperature"])


def test_sample_time_variants():
    assert _sample_time({"timeOfSample": 123}) is None
    assert _sample_time({"timeOfSample": "not-a-date"}) is None
    assert _sample_time({"timeOfSample": "2026-01-01T00:00:00"}) is None
    aware = "2026-01-01T00:00:00+00:00"
    assert _sample_time({"timeOfSample": aware}) == datetime.fromisoformat(aware)


def _reading(value, time_of_sample=None):
    reading = {
        "namespace": "Alexa.TemperatureSensor",
        "name": "temperature",
        "value": value,
    }
    if time_of_sample is not None:
        reading["timeOfSample"] = time_of_sample
    return reading


def test_retain_samples_rival_instance_none_branches():
    tagged = {
        **_reading(21, "2026-01-01T12:00:00Z"),
        "instance": "TemperatureSensor-1",
    }
    untagged = _reading(25, "2026-01-01T12:05:00Z")
    merged, observed = retain_entity_samples(
        ["entity"],
        {"entity": [tagged]},
        None,
        {"entity": [untagged]},
        poll_sequence=1,
        now=1.0,
        ttl=None,
    )
    assert merged["entity"] == [untagged]
    assert ("entity", ("Alexa.TemperatureSensor", "temperature", None)) in observed
    assert (
        "entity",
        ("Alexa.TemperatureSensor", "temperature", "TemperatureSensor-1"),
    ) not in observed

    # An older untagged sample cannot replace the tagged sample.
    older_untagged = _reading(20, "2026-01-01T11:55:00Z")
    merged, _ = retain_entity_samples(
        ["entity"],
        {"entity": [tagged]},
        None,
        {"entity": [older_untagged]},
        poll_sequence=1,
        now=2.0,
        ttl=None,
    )
    assert merged["entity"] == [tagged]

    # A different property name is not a rival, so both samples are kept.
    other_tagged = {
        **_reading(21, "2026-01-01T12:00:00Z"),
        "instance": "TemperatureSensor-1",
    }
    other_name = {**other_tagged, "name": "other"}
    distinct = _reading(25, "2026-01-01T12:05:00Z")
    merged, _ = retain_entity_samples(
        ["entity"],
        {"entity": [other_name]},
        None,
        {"entity": [distinct]},
        poll_sequence=1,
        now=3.0,
        ttl=None,
    )
    assert len(merged["entity"]) == 2
    assert distinct in merged["entity"]
    assert other_name in merged["entity"]


# ---------------------------------------------------------------------------
# Coordinator parsing helpers
# ---------------------------------------------------------------------------


def test_parse_wrappers_from_coordinator():
    coordinator = _coordinator(
        [
            {
                "namespace": "Alexa.TemperatureSensor",
                "name": "temperature",
                "value": 21.5,
            },
            {
                "namespace": "Alexa.RangeController",
                "name": "rangeValue",
                "instance": "9",
                "value": 12,
            },
            {
                "namespace": "Alexa.BrightnessController",
                "name": "brightness",
                "value": 40,
            },
            {
                "namespace": "Alexa.ColorTemperatureController",
                "name": "colorTemperatureInKelvin",
                "value": 2700,
            },
            {
                "namespace": "Alexa.ColorController",
                "name": "color",
                "value": {"hue": 120, "saturation": 0.5},
            },
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "ON",
            },
            {
                "namespace": "Alexa.SecurityPanelController",
                "name": "armState",
                "value": "ARMED_AWAY",
            },
            {
                "namespace": "Alexa.ContactSensor",
                "name": "detectionState",
                "value": True,
            },
        ]
    )

    assert parse_temperature_from_coordinator(coordinator, "entity", debug=True) == 21.5
    assert (
        parse_air_quality_from_coordinator(coordinator, "entity", "9", debug=True) == 12
    )
    assert parse_brightness_from_coordinator(coordinator, "entity", None) == 40
    assert parse_color_temp_from_coordinator(coordinator, "entity", None) == 2700
    assert parse_color_from_coordinator(coordinator, "entity", None) == (
        120,
        0.5,
        1,
    )
    assert parse_power_from_coordinator(coordinator, "entity", None) == "ON"
    assert parse_guard_state_from_coordinator(coordinator, "entity") == "ARMED_AWAY"
    assert parse_detection_state_from_coordinator(coordinator, "entity") is True


def test_parse_color_defaults_and_missing():
    coordinator = _coordinator(
        [
            {
                "namespace": "Alexa.ColorController",
                "name": "color",
                "value": {},
            }
        ]
    )
    assert parse_color_from_coordinator(coordinator, "entity", None) == (0, 0, 1)
    assert (
        parse_color_from_coordinator(
            SimpleNamespace(data={"entity": []}), "entity", None
        )
        is None
    )


def test_parse_value_from_coordinator_debug_and_multiple_matches(monkeypatch):
    since = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    _freeze_entity_clock(monkeypatch, since)
    old_time = (since - timedelta(seconds=5)).isoformat()
    new_time = (since + timedelta(seconds=5)).isoformat()
    coordinator = _coordinator(
        [
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "OLD",
                "timeOfSample": old_time,
            },
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "NEW",
                "timeOfSample": new_time,
            },
        ]
    )
    assert (
        parse_value_from_coordinator(
            coordinator,
            "entity",
            "Alexa.PowerController",
            "powerState",
            since=since,
            debug=True,
        )
        == "NEW"
    )

    # A matching state that is too old is skipped and reported.
    old_only = _coordinator(
        [
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "OLD",
                "timeOfSample": old_time,
            }
        ]
    )
    assert (
        parse_value_from_coordinator(
            old_only,
            "entity",
            "Alexa.PowerController",
            "powerState",
            since=since,
            debug=True,
        )
        is None
    )

    # Non-matching instances are ignored; missing entity data logs when debug.
    mismatched = _coordinator(
        [
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "instance": "8",
                "value": "WRONG",
            },
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "UNTAGGED",
            },
        ]
    )
    assert (
        parse_value_from_coordinator(
            mismatched,
            "entity",
            "Alexa.PowerController",
            "powerState",
            instance="9",
            debug=True,
        )
        is None
    )
    assert (
        parse_value_from_coordinator(
            SimpleNamespace(data=None),
            "entity",
            "Alexa.PowerController",
            "powerState",
            debug=True,
        )
        is None
    )
    assert (
        parse_value_from_coordinator(
            SimpleNamespace(data={"other": []}),
            "entity",
            "Alexa.PowerController",
            "powerState",
            debug=True,
        )
        is None
    )


def test_is_cap_state_still_acceptable_branches(monkeypatch):
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    _freeze_entity_clock(monkeypatch, now)
    assert is_cap_state_still_acceptable({}, None) is True
    # Older than the requested-state TTL: accept even without a timestamp.
    old_since = now - timedelta(seconds=30)
    assert is_cap_state_still_acceptable({}, old_since) is True
    # Within the TTL, missing/invalid/older samples are rejected.
    assert is_cap_state_still_acceptable({}, now) is False
    assert is_cap_state_still_acceptable({"timeOfSample": "bad"}, now) is False
    older = {"timeOfSample": (now - timedelta(seconds=5)).isoformat()}
    assert is_cap_state_still_acceptable(older, now) is False
    newer = {"timeOfSample": (now + timedelta(seconds=5)).isoformat()}
    assert is_cap_state_still_acceptable(newer, now) is True
    equal = {"timeOfSample": now.isoformat()}
    assert is_cap_state_still_acceptable(equal, now) is True
