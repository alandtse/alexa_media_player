"""Test the alexa_entity module utility functions."""

import asyncio
from datetime import timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alexapy import AlexaAPI
from alexapy.errors import AlexapyConnectionError
import pytest

from custom_components.alexa_media.alexa_entity import (
    _RETAINED_SAMPLE_TTL,
    get_entity_data,
    has_capability,
    is_hue_v1,
    is_known_ha_bridge,
    is_local,
    is_skill,
    parse_availability_from_coordinator,
    retain_entity_samples,
    sensor_polling_endpoints,
)


class TestHasCapability:
    """Test the has_capability function."""

    def test_has_capability_with_valid_interface(self):
        """Test has_capability returns True when interface and property match."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.PowerController",
                    "properties": {
                        "retrievable": True,
                        "proactivelyReported": False,
                        "supported": [{"name": "powerState"}],
                    },
                }
            ]
        }

        assert has_capability(appliance, "Alexa.PowerController", "powerState")

    def test_has_capability_with_proactively_reported(self):
        """Test has_capability returns True when proactivelyReported is True."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.BrightnessController",
                    "properties": {
                        "retrievable": False,
                        "proactivelyReported": True,
                        "supported": [{"name": "brightness"}],
                    },
                }
            ]
        }

        assert has_capability(appliance, "Alexa.BrightnessController", "brightness")

    def test_has_capability_no_matching_interface(self):
        """Test has_capability returns False when interface doesn't match."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.PowerController",
                    "properties": {
                        "retrievable": True,
                        "proactivelyReported": False,
                        "supported": [{"name": "powerState"}],
                    },
                }
            ]
        }

        assert not has_capability(appliance, "Alexa.BrightnessController", "brightness")

    def test_has_capability_no_matching_property(self):
        """Test has_capability returns False when property doesn't match."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.PowerController",
                    "properties": {
                        "retrievable": True,
                        "proactivelyReported": False,
                        "supported": [{"name": "powerState"}],
                    },
                }
            ]
        }

        assert not has_capability(appliance, "Alexa.PowerController", "brightness")

    def test_has_capability_no_properties(self):
        """Test has_capability returns False when properties are missing."""
        appliance = {"capabilities": [{"interfaceName": "Alexa.PowerController"}]}

        assert not has_capability(appliance, "Alexa.PowerController", "powerState")

    def test_has_capability_not_retrievable_or_reported(self):
        """Test has_capability returns False when not retrievable or proactively reported."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.PowerController",
                    "properties": {
                        "retrievable": False,
                        "proactivelyReported": False,
                        "supported": [{"name": "powerState"}],
                    },
                }
            ]
        }

        assert not has_capability(appliance, "Alexa.PowerController", "powerState")

    def test_has_capability_empty_capabilities(self):
        """Test has_capability returns False when capabilities list is empty."""
        appliance = {"capabilities": []}

        assert not has_capability(appliance, "Alexa.PowerController", "powerState")

    def test_has_capability_multiple_properties(self):
        """Test has_capability with multiple supported properties."""
        appliance = {
            "capabilities": [
                {
                    "interfaceName": "Alexa.ColorController",
                    "properties": {
                        "retrievable": True,
                        "proactivelyReported": False,
                        "supported": [
                            {"name": "color"},
                            {"name": "colorTemperatureInKelvin"},
                        ],
                    },
                }
            ]
        }

        assert has_capability(appliance, "Alexa.ColorController", "color")
        assert has_capability(
            appliance, "Alexa.ColorController", "colorTemperatureInKelvin"
        )
        assert not has_capability(appliance, "Alexa.ColorController", "brightness")


class TestIsHueV1:
    """Test the is_hue_v1 function."""

    def test_is_hue_v1_true(self):
        """Test is_hue_v1 returns True for Royal Philips Electronics."""
        appliance = {"manufacturerName": "Royal Philips Electronics"}
        assert is_hue_v1(appliance)

    def test_is_hue_v1_false_different_manufacturer(self):
        """Test is_hue_v1 returns False for different manufacturer."""
        appliance = {"manufacturerName": "Amazon"}
        assert not is_hue_v1(appliance)

    def test_is_hue_v1_false_no_manufacturer(self):
        """Test is_hue_v1 returns False when manufacturerName is missing."""
        appliance = {}
        assert not is_hue_v1(appliance)

    def test_is_hue_v1_false_none_manufacturer(self):
        """Test is_hue_v1 returns False when manufacturerName is None."""
        appliance = {"manufacturerName": None}
        assert not is_hue_v1(appliance)


class TestIsSkill:
    """Test the is_skill function."""

    def test_is_skill_true(self):
        """Test is_skill returns True when namespace is SKILL."""
        appliance = {"driverIdentity": {"namespace": "SKILL"}}
        assert is_skill(appliance)

    def test_is_skill_false_different_namespace(self):
        """Test is_skill returns False for different namespace."""
        appliance = {"driverIdentity": {"namespace": "OTHER"}}
        assert not is_skill(appliance)

    def test_is_skill_false_no_driver_identity(self):
        """Test is_skill returns False when driverIdentity is missing."""
        appliance = {}
        assert not is_skill(appliance)

    def test_is_skill_false_no_namespace(self):
        """Test is_skill returns False when namespace is missing."""
        appliance = {"driverIdentity": {}}
        assert not is_skill(appliance)

    def test_is_skill_false_empty_namespace(self):
        """Test is_skill returns False when namespace is empty."""
        appliance = {"driverIdentity": {"namespace": ""}}
        assert not is_skill(appliance)


class TestIsKnownHaBridge:
    """Test the is_known_ha_bridge function."""

    def test_is_known_ha_bridge_none(self):
        """Test is_known_ha_bridge returns False for None input."""
        assert not is_known_ha_bridge(None)

    def test_is_known_ha_bridge_t0bst4r(self):
        """Test is_known_ha_bridge returns True for t0bst4r manufacturer."""
        appliance = {"manufacturerName": "t0bst4r"}
        assert is_known_ha_bridge(appliance)

    def test_is_known_ha_bridge_matterbridge(self):
        """Test is_known_ha_bridge returns True for Matterbridge manufacturer."""
        appliance = {"manufacturerName": "Matterbridge"}
        assert is_known_ha_bridge(appliance)

    def test_is_known_ha_bridge_false(self):
        """Test is_known_ha_bridge returns False for unknown manufacturer."""
        appliance = {"manufacturerName": "Amazon"}
        assert not is_known_ha_bridge(appliance)

    def test_is_known_ha_bridge_no_manufacturer(self):
        """Test is_known_ha_bridge returns False when manufacturerName is missing."""
        appliance = {}
        assert not is_known_ha_bridge(appliance)


class TestIsLocal:
    """Test the is_local function."""

    def test_is_local_with_connected_via(self):
        """Test is_local returns True when connectedVia is present."""
        appliance = {"connectedVia": "Echo Dot"}
        assert is_local(appliance)

    def test_is_local_voice_enabled_not_skill(self):
        """Test is_local returns True for voice enabled device that's not a skill."""
        appliance = {
            "applianceTypes": ["ALEXA_VOICE_ENABLED"],
            "driverIdentity": {"namespace": "OTHER"},
        }
        assert is_local(appliance)

    def test_is_local_voice_enabled_skill(self):
        """Test is_local returns False for voice enabled device that's a skill."""
        appliance = {
            "applianceTypes": ["ALEXA_VOICE_ENABLED"],
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert not is_local(appliance)

    def test_is_local_ledvance_not_skill(self):
        """Test is_local returns True for Ledvance device that's not a skill."""
        appliance = {
            "manufacturerName": "Ledvance",
            "driverIdentity": {"namespace": "OTHER"},
        }
        assert is_local(appliance)

    def test_is_local_sengled_not_skill(self):
        """Test is_local returns True for Sengled device that's not a skill."""
        appliance = {
            "manufacturerName": "Sengled",
            "driverIdentity": {"namespace": "OTHER"},
        }
        assert is_local(appliance)

    def test_is_local_amazon_not_skill(self):
        """Test is_local returns True for Amazon device that's not a skill."""
        appliance = {
            "manufacturerName": "Amazon",
            "driverIdentity": {"namespace": "OTHER"},
        }
        assert is_local(appliance)

    def test_is_local_ledvance_skill(self):
        """Test is_local returns False for Ledvance device that's a skill."""
        appliance = {
            "manufacturerName": "Ledvance",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert not is_local(appliance)

    def test_is_local_unknown_manufacturer(self):
        """Test is_local returns False for unknown manufacturer without other flags."""
        appliance = {"manufacturerName": "Unknown"}
        # This should return False as the final zigbee pattern check will fail
        result = is_local(appliance)
        assert result is False

    def test_is_local_empty_appliance(self):
        """Test is_local returns False for empty appliance."""
        appliance = {}
        result = is_local(appliance)
        assert result is False

    def test_is_local_zigbee_pattern_match(self):
        """Test is_local returns True for valid zigbee pattern."""
        appliance = {"applianceId": "AAA_SonarCloudService_AB:CD:EF:12:34:56:78:90"}
        result = is_local(appliance)
        assert result is True

    def test_is_local_zigbee_pattern_no_match(self):
        """Test is_local returns False for invalid zigbee pattern."""
        appliance = {"applianceId": "invalid_pattern"}
        result = is_local(appliance)
        assert result is False

    def test_is_local_third_party_smartlife_skill(self):
        """Test is_local returns True for SmartLife skill-connected device."""
        appliance = {
            "manufacturerName": "SmartLife",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert is_local(appliance)

    def test_is_local_third_party_smartthings_skill(self):
        """Test is_local returns True for SmartThings skill-connected device."""
        appliance = {
            "manufacturerName": "SmartThings",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert is_local(appliance)

    def test_is_local_third_party_tuya_skill(self):
        """Test is_local returns True for Tuya skill-connected device."""
        appliance = {
            "manufacturerName": "Tuya",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert is_local(appliance)

    def test_is_local_loopback_home_assistant(self):
        """Test is_local returns False for Home Assistant bridge loopback."""
        appliance = {
            "manufacturerName": "Home Assistant",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert not is_local(appliance)
        # Verify loopback exclusion takes precedence even when combined with an allowed brand
        appliance["manufacturerName"] = "Home Assistant Tuya"
        assert not is_local(appliance)

    def test_is_local_loopback_nodered(self):
        """Test is_local returns False for Node-RED bridge loopback."""
        appliance = {
            "manufacturerName": "Node-RED",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert not is_local(appliance)
        appliance["manufacturerName"] = "Node-RED SmartLife"
        assert not is_local(appliance)

    def test_is_local_loopback_matterbridge(self):
        """Test is_local returns False for Matterbridge loopback."""
        appliance = {
            "manufacturerName": "Matterbridge",
            "driverIdentity": {"namespace": "SKILL"},
        }
        assert not is_local(appliance)
        appliance["manufacturerName"] = "Matterbridge SmartThings"
        assert not is_local(appliance)


class TestParseAvailabilityFromCoordinator:
    """Test the parse_availability_from_coordinator function."""

    class MockCoordinator:
        """Mock DataUpdateCoordinator for availability tests."""

        def __init__(self, data=None, last_update_success=True):
            self.data = data
            self.last_update_success = last_update_success

    def test_coordinator_failed_update(self):
        """Test returns False when coordinator last_update_success is False."""
        coord = self.MockCoordinator(data={"dev1": []}, last_update_success=False)
        assert parse_availability_from_coordinator(coord, "dev1") is False

    def test_coordinator_missing_entity_assumed_available(self):
        """Test returns True (assumed available) when entity is not in coordinator data."""
        coord = self.MockCoordinator(data={"dev1": []})
        assert parse_availability_from_coordinator(coord, "dev2") is True

    def test_coordinator_empty_data(self):
        """Test returns False when coordinator data is None."""
        coord = self.MockCoordinator(data=None)
        assert parse_availability_from_coordinator(coord, "dev1") is False

    def test_entity_with_empty_states(self):
        """Test returns False when entity states list is empty."""
        coord = self.MockCoordinator(data={"dev1": []})
        assert parse_availability_from_coordinator(coord, "dev1") is False

    def test_entity_online_ok(self):
        """Test returns True when EndpointHealth connectivity is OK."""
        coord = self.MockCoordinator(
            data={
                "dev1": [
                    {
                        "namespace": "Alexa.EndpointHealth",
                        "name": "connectivity",
                        "value": {"value": "OK"},
                    },
                    {
                        "namespace": "Alexa.PowerController",
                        "name": "powerState",
                        "value": "ON",
                    },
                ]
            }
        )
        assert parse_availability_from_coordinator(coord, "dev1") is True

    def test_entity_unreachable_endpoint_health(self):
        """Test returns False when EndpointHealth connectivity is UNREACHABLE."""
        coord = self.MockCoordinator(
            data={
                "dev1": [
                    {
                        "namespace": "Alexa.EndpointHealth",
                        "name": "connectivity",
                        "value": {"value": "UNREACHABLE"},
                    }
                ]
            }
        )
        assert parse_availability_from_coordinator(coord, "dev1") is False

    def test_entity_with_hard_error_codes(self):
        """Test returns False when hard unrecoverable error code is present."""
        for error_code in (
            "ENDPOINT_UNREACHABLE",
            "NO_SUCH_ENDPOINT",
            "DEVICE_DELETED",
            "DEVICE_OFFLINE",
            "UNREACHABLE",
        ):
            coord = self.MockCoordinator(
                data={
                    "dev1": [
                        {
                            "namespace": "Alexa.EndpointHealth",
                            "name": "connectivity",
                            "value": {"value": "OK"},
                            "error": error_code,
                        }
                    ]
                }
            )
            assert parse_availability_from_coordinator(coord, "dev1") is False

    @pytest.mark.asyncio
    async def test_recovery_after_device_offline_without_endpoint_health(
        self, monkeypatch
    ):
        """A device that recovers with power state becomes available without EndpointHealth."""
        login = object()
        power_on = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        offline_resp = {
            "deviceStates": [],
            "errors": [{"entity": {"entityId": "dev1"}, "code": "DEVICE_OFFLINE"}],
        }
        recovered_resp = {
            "deviceStates": [
                {
                    "entity": {"entityId": "dev1"},
                    "capabilityStates": [json.dumps(power_on)],
                }
            ],
            "errors": [],
        }
        monkeypatch.setattr(
            AlexaAPI,
            "get_entity_state",
            AsyncMock(side_effect=[offline_resp, recovered_resp]),
        )

        data1 = await get_entity_data(login, ["dev1"])
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(data1), "dev1")
            is False
        )

        data2 = await get_entity_data(login, ["dev1"], previous=data1)
        assert data2 == {"dev1": [power_on]}
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(data2), "dev1")
            is True
        )

    @pytest.mark.asyncio
    async def test_null_response_fields_do_not_fail_poll(self, monkeypatch):
        """Null deviceStates, errors, and capabilityStates fields are tolerated."""
        login = object()
        monkeypatch.setattr(
            AlexaAPI,
            "get_entity_state",
            AsyncMock(
                side_effect=[
                    {"deviceStates": None, "errors": None},
                    {
                        "deviceStates": [
                            {
                                "entity": {"entityId": "dev1"},
                                "capabilityStates": None,
                            }
                        ],
                        "errors": None,
                    },
                ]
            ),
        )

        data1 = await get_entity_data(login, ["dev1"])
        assert data1 == {}

        power_on = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        data2 = await get_entity_data(login, ["dev1"], previous={"dev1": [power_on]})
        assert data2 == {"dev1": [power_on]}

    @pytest.mark.asyncio
    async def test_duplicate_id_valid_capabilities_suppresses_error(self, monkeypatch):
        """Valid capability data takes precedence over a duplicate-ID error."""
        login = object()
        power_on = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        monkeypatch.setattr(
            AlexaAPI,
            "get_entity_state",
            AsyncMock(
                return_value={
                    "deviceStates": [
                        {
                            "entity": {"entityId": "dev1"},
                            "capabilityStates": [json.dumps(power_on)],
                        }
                    ],
                    "errors": [
                        {"entity": {"entityId": "dev1"}, "code": "DEVICE_OFFLINE"}
                    ],
                }
            ),
        )

        data = await get_entity_data(login, ["dev1"])
        assert data == {"dev1": [power_on]}
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(data), "dev1")
            is True
        )

    @pytest.mark.asyncio
    async def test_duplicate_id_empty_capabilities_keeps_offline_error(
        self, monkeypatch
    ):
        """An empty state row does not suppress an explicit offline error."""
        login = object()
        cached_power = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        monkeypatch.setattr(
            AlexaAPI,
            "get_entity_state",
            AsyncMock(
                return_value={
                    "deviceStates": [
                        {
                            "entity": {"entityId": "dev1"},
                            "capabilityStates": [],
                        }
                    ],
                    "errors": [
                        {"entity": {"entityId": "dev1"}, "code": "DEVICE_OFFLINE"}
                    ],
                }
            ),
        )

        data = await get_entity_data(login, ["dev1"], previous={"dev1": [cached_power]})
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(data), "dev1")
            is False
        )

    def test_retain_entity_samples_clears_polling_error_on_recovery(self):
        """Retained polling errors clear immediately when usable capability data arrives."""
        power_on = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        offline_error = {
            "namespace": "__alexa_media_polling_error__",
            "error": "DEVICE_OFFLINE",
        }
        merged1, seen1 = retain_entity_samples(
            ["dev1"],
            None,
            None,
            {"dev1": [offline_error]},
            poll_sequence=1,
            now=100.0,
            ttl=timedelta(minutes=5),
        )
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(merged1), "dev1")
            is False
        )

        # Within the retention TTL, returning usable capability state clears the error.
        merged2, seen2 = retain_entity_samples(
            ["dev1"],
            merged1,
            seen1,
            {"dev1": [power_on]},
            poll_sequence=2,
            now=130.0,
            ttl=timedelta(minutes=5),
        )
        assert merged2 == {"dev1": [power_on]}
        assert ("dev1", ("__alexa_media_polling_error__", None, None)) not in seen2
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(merged2), "dev1")
            is True
        )

    @pytest.mark.parametrize("newer_has_error", [True, False])
    def test_retain_entity_samples_ignores_status_of_an_older_poll(
        self, newer_has_error
    ):
        """An older poll that answers late does not undo a newer status."""
        power_on = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        offline_error = {
            "namespace": "__alexa_media_polling_error__",
            "error": "DEVICE_OFFLINE",
        }
        newer, older = (
            (offline_error, power_on) if newer_has_error else (power_on, offline_error)
        )
        merged, seen = retain_entity_samples(
            ["dev1"],
            None,
            None,
            {"dev1": [newer]},
            poll_sequence=2,
            now=100.0,
            ttl=timedelta(minutes=5),
        )
        merged, _ = retain_entity_samples(
            ["dev1"],
            merged,
            seen,
            {"dev1": [older]},
            poll_sequence=1,
            now=99.0,
            ttl=timedelta(minutes=5),
        )

        available = parse_availability_from_coordinator(
            self.MockCoordinator(merged), "dev1"
        )
        assert available is not newer_has_error

    @pytest.mark.parametrize(
        ("latest_time", "latest_now"),
        [
            pytest.param("2026-12-22T03:00:05+00:00", 100.0, id="older_timestamp"),
            pytest.param(None, 500.0, id="sample_expired"),
        ],
    )
    def test_retain_entity_samples_remembers_the_latest_poll(
        self, latest_time, latest_now
    ):
        """A late error is out of date even if no sample has the newer sequence."""
        power = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
            "timeOfSample": "2026-12-22T03:00:10+00:00",
        }
        offline_error = {
            "namespace": "__alexa_media_polling_error__",
            "error": "DEVICE_OFFLINE",
        }
        # The latest poll returns an older timestamp, or nothing after expiry.
        latest = [{**power, "timeOfSample": latest_time}] if latest_time else []
        merged, seen = None, None
        for sequence, now, current in (
            (1, 90.0, [power]),
            (3, 95.0, [power] if latest_time is None else latest),
            (4, latest_now, latest),
            (2, 92.0, [offline_error]),
        ):
            merged, seen = retain_entity_samples(
                ["dev1", "dev2"],
                merged,
                seen,
                # The second device keeps the result from being empty.
                {"dev1": current, "dev2": [power]},
                poll_sequence=sequence,
                now=now,
                ttl=timedelta(minutes=5),
            )

        assert parse_availability_from_coordinator(self.MockCoordinator(merged), "dev1")
        # The sample is kept while fresh and gone once expired.
        assert merged.get("dev1") == ([power] if latest_time else None)

    def test_retain_entity_samples_keeps_hard_error_over_transient_error(self):
        """A non-hard polling error must not clear a retained hard offline error."""
        offline_error = {
            "namespace": "__alexa_media_polling_error__",
            "error": "DEVICE_OFFLINE",
        }
        transient_error = {
            "namespace": "__alexa_media_polling_error__",
            "error": "TEMPORARY_THROTTLE",
        }
        merged1, seen1 = retain_entity_samples(
            ["dev1"],
            None,
            None,
            {"dev1": [offline_error]},
            poll_sequence=1,
            now=100.0,
            ttl=timedelta(minutes=5),
        )
        merged2, _seen2 = retain_entity_samples(
            ["dev1"],
            merged1,
            seen1,
            {"dev1": [transient_error]},
            poll_sequence=2,
            now=130.0,
            ttl=timedelta(minutes=5),
        )
        assert merged2 == {"dev1": [offline_error]}
        assert (
            parse_availability_from_coordinator(self.MockCoordinator(merged2), "dev1")
            is False
        )

    @pytest.mark.asyncio
    async def test_get_entity_data_logs_invalid_capability_state(
        self, monkeypatch, caplog
    ):
        """Malformed or non-dict capabilityStates emit debug logs without failing."""
        valid_power = {
            "namespace": "Alexa.PowerController",
            "name": "powerState",
            "value": "ON",
        }
        monkeypatch.setattr(
            AlexaAPI,
            "get_entity_state",
            AsyncMock(
                return_value={
                    "deviceStates": [
                        {
                            "entity": {"entityId": "dev1"},
                            "capabilityStates": [
                                "{not-json",
                                "null",
                                json.dumps(valid_power),
                            ],
                        }
                    ]
                }
            ),
        )
        logger = "custom_components.alexa_media.alexa_entity"
        with caplog.at_level(logging.DEBUG, logger=logger):
            data = await get_entity_data(object(), ["dev1"])

        assert data == {"dev1": [valid_power]}
        assert "Failed to parse capability state for dev1" in caplog.text
        assert "Ignoring non-dict capability state for dev1" in caplog.text
        assert "{not-json" not in caplog.text


@pytest.mark.asyncio
async def test_graphql_sensor_poll_keeps_missing_instances_and_recovers(monkeypatch):
    """A failed GraphQL poll leaves the last samples intact without a Phoenix retry."""
    login = SimpleNamespace(email="test@example.com")
    snapshot = [
        {"id": "endpoint", "legacyAppliance": {"entityId": "aqm"}},
    ]
    pm = {
        "namespace": "Alexa.RangeController",
        "name": "rangeValue",
        "instance": "9",
        "value": 11,
        "timeOfSample": "2026-11-27T12:34:00Z",
    }
    voc = {**pm, "instance": "3", "value": 82}
    recovered_pm = {
        **pm,
        "instance": 9,
        "value": 17,
        "timeOfSample": "2026-11-27T12:35:00Z",
    }
    recovered_voc = {**voc, "value": 85, "timeOfSample": "2026-11-27T12:36:00Z"}
    gql = AsyncMock(
        side_effect=[
            None,
            AlexapyConnectionError(),
            {"aqm": [recovered_pm]},
            {"aqm": [recovered_voc]},
        ]
    )
    legacy = AsyncMock(
        return_value={
            "deviceStates": [
                {
                    "entity": {"entityId": "guard"},
                    "capabilityStates": ['{"name": "armState", "value": "DISARMED"}'],
                }
            ]
        }
    )
    monkeypatch.setattr(AlexaAPI, "get_entity_state_gql", gql, raising=False)
    monkeypatch.setattr(AlexaAPI, "get_entity_state", legacy)

    previous = {"aqm": [pm, voc], "unmonitored": [pm]}
    for expected in (
        [pm, voc],
        [pm, voc],
        [recovered_pm, voc],
        [recovered_pm, recovered_voc],
    ):
        previous = await get_entity_data(
            login, ["aqm", "guard"], endpoints=snapshot, previous=previous
        )
        assert previous == {
            "aqm": expected,
            "guard": [{"name": "armState", "value": "DISARMED"}],
        }
        gql.assert_awaited_with(login, ["aqm"], endpoints=snapshot)
        legacy.assert_awaited_with(login, entity_ids=["guard"])


def test_sensor_polling_endpoints_requires_explicit_sensor_mapping():
    """Legacy-only discovery and entities with other capabilities stay on Phoenix."""
    rows = [
        {"id": "one", "legacyAppliance": {"entityId": "aqm"}},
        {"legacyAppliance": {"entityId": "unmapped"}},
        {"id": "two", "legacyAppliance": {"entityId": "shared"}},
        {"id": "three", "legacyAppliance": {"entityId": "guard"}},
        {"id": "four", "legacyAppliance": None},
    ]
    assert sensor_polling_endpoints(
        rows,
        {
            "temperature": [{"id": "aqm"}, {"id": "unmapped"}, {"id": "shared"}],
            "air_quality": [{"id": "aqm"}],
            "binary_sensor": [{"id": "shared"}],
            "guard": [{"id": "guard"}],
        },
    ) == [rows[0]]


@pytest.mark.asyncio
async def test_mixed_poll_returns_graphql_state_when_phoenix_times_out(monkeypatch):
    """A blocked legacy read cannot discard a successful GraphQL read."""
    login = SimpleNamespace(email="test@example.com")
    snapshot = [{"id": "endpoint", "legacyAppliance": {"entityId": "temperature"}}]
    reading = {
        "namespace": "Alexa.TemperatureSensor",
        "name": "temperature",
        "value": 19,
    }
    guard = {"namespace": "Alexa.SecurityPanelController", "name": "armState"}

    async def blocked_legacy(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "custom_components.alexa_media.alexa_entity._LEGACY_MIXED_POLL_TIMEOUT", 0.01
    )
    monkeypatch.setattr(
        AlexaAPI,
        "get_entity_state_gql",
        AsyncMock(return_value={"temperature": [reading]}),
        raising=False,
    )
    monkeypatch.setattr(AlexaAPI, "get_entity_state", blocked_legacy)
    async with asyncio.timeout(1):
        state = await get_entity_data(
            login,
            ["temperature", "guard"],
            endpoints=snapshot,
            previous={"guard": [guard]},
        )
    assert state == {"temperature": [reading], "guard": [guard]}


@pytest.mark.asyncio
@pytest.mark.parametrize("response_kind", ["none", "empty", "partial", "empty_states"])
async def test_mixed_poll_retains_omitted_phoenix_samples(monkeypatch, response_kind):
    """Keep old Phoenix samples and publish fresh GraphQL and Phoenix data."""
    login = object()
    snapshot = [{"id": "endpoint", "legacyAppliance": {"entityId": "temperature"}}]
    reading = {
        "namespace": "Alexa.TemperatureSensor",
        "name": "temperature",
        "value": 21,
    }
    power = {"namespace": "Alexa.PowerController", "name": "powerState", "value": "OFF"}
    brightness = {
        "namespace": "Alexa.BrightnessController",
        "name": "brightness",
        "value": 40,
        "timeOfSample": "2026-11-27T12:34:00Z",
    }
    guard = {"namespace": "Alexa.SecurityPanelController", "name": "armState"}
    fresh_power = {**power, "value": "ON"}
    responses = {
        "none": None,
        "empty": {"deviceStates": []},
        "partial": {
            "deviceStates": [
                {
                    "entity": {"entityId": "light"},
                    "capabilityStates": [json.dumps(fresh_power)],
                }
            ]
        },
        "empty_states": {
            "deviceStates": [{"entity": {"entityId": "light"}, "capabilityStates": []}]
        },
    }
    monkeypatch.setattr(
        AlexaAPI,
        "get_entity_state_gql",
        AsyncMock(return_value={"temperature": [reading]}),
        raising=False,
    )
    monkeypatch.setattr(
        AlexaAPI, "get_entity_state", AsyncMock(return_value=responses[response_kind])
    )
    assert await get_entity_data(
        login,
        ["temperature", "light", "guard"],
        endpoints=snapshot,
        previous={
            "light": [power, brightness],
            "guard": [guard],
            "unmonitored": [guard],
        },
    ) == {
        "temperature": [reading],
        "light": [fresh_power if response_kind == "partial" else power, brightness],
        "guard": [guard],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "error_type", "detail"),
    [
        ("GraphQL", AlexapyConnectionError, "connection failed (OSError)"),
        ("Phoenix", AlexapyConnectionError, "connection failed (OSError)"),
        ("Phoenix", TimeoutError, "polling budget"),
    ],
)
async def test_mixed_poll_diagnostics_preserve_samples(
    monkeypatch, caplog, backend, error_type, detail
):
    """Identify backend outages without exposing request or account details."""
    login = SimpleNamespace(email="sample@example.com")
    snapshot = [{"id": "endpoint", "legacyAppliance": {"entityId": "temperature"}}]
    temp = {
        "namespace": "Alexa.TemperatureSensor",
        "name": "temperature",
        "value": 19,
        "timeOfSample": "2026-11-27T12:34:00Z",
    }
    guard = {
        "namespace": "Alexa.SecurityPanelController",
        "name": "armState",
        "value": "DISARMED",
        "timeOfSample": "2026-11-27T12:34:00Z",
    }
    previous = {"temperature": [temp], "guard": [guard]}
    error = error_type(f"token=SECRET_TOKEN, email={login.email}")
    error.__cause__ = OSError("Cookie: SECRET_COOKIE")
    graph = AsyncMock(
        side_effect=error if backend == "GraphQL" else None,
        return_value={"temperature": [temp]},
    )
    phoenix = AsyncMock(
        side_effect=error if backend == "Phoenix" else None,
        return_value={
            "deviceStates": [
                {
                    "entity": {"entityId": "guard"},
                    "capabilityStates": [json.dumps(guard)],
                }
            ]
        },
    )
    monkeypatch.setattr(AlexaAPI, "get_entity_state_gql", graph, raising=False)
    monkeypatch.setattr(AlexaAPI, "get_entity_state", phoenix)
    logger = "custom_components.alexa_media.alexa_entity"
    with caplog.at_level(logging.DEBUG, logger=logger):
        assert (
            await get_entity_data(
                login,
                ["temperature", "guard"],
                endpoints=snapshot,
                previous=previous,
            )
            == previous
        )
    messages = [record for record in caplog.records if record.name == logger]
    assert len(messages) == 1
    assert messages[0].levelno == logging.DEBUG
    assert not messages[0].exc_info
    assert f"{backend} state poll failed for s****e@e*********m" in caplog.text
    assert error_type.__name__ in caplog.text
    assert detail in caplog.text
    assert login.email not in caplog.text
    assert "SECRET_TOKEN" not in caplog.text
    assert "SECRET_COOKIE" not in caplog.text
    graph.assert_awaited_once_with(login, ["temperature"], endpoints=snapshot)
    phoenix.assert_awaited_once_with(login, entity_ids=["guard"])


class TestRetainedSampleExpiry:
    """A retained sample must expire once it stops being reported."""

    entity_id = "sensor.room_temperature"

    @staticmethod
    def _reading(value: int, time_of_sample: str | None = None):
        sample = {
            "namespace": "Alexa.TemperatureSensor",
            "name": "temperature",
            "value": value,
        }
        if time_of_sample is not None:
            sample["timeOfSample"] = time_of_sample
        return sample

    def test_retained_sample_expires_after_the_ttl(self):
        """A device that stops answering goes unknown instead of republishing.

        timeOfSample is deliberately years old: Alexa leaves it untouched while
        a reading is stable, so expiry has to follow observation recency.
        """
        stale = self._reading(21, "2020-01-01T00:00:00+00:00")
        merged, seen = retain_entity_samples(
            [self.entity_id],
            {self.entity_id: [stale]},
            None,
            {self.entity_id: [stale]},
            poll_sequence=1,
            now=100.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged[self.entity_id] == [stale]

        merged, seen = retain_entity_samples(
            [self.entity_id],
            merged,
            seen,
            {},
            poll_sequence=2,
            now=100.0 + _RETAINED_SAMPLE_TTL.total_seconds() + 1,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged.get(self.entity_id, []) == []

    def test_retained_sample_survives_an_omitted_poll(self):
        """Omission inside the window still keeps the last reading (#3705)."""
        reading = self._reading(21, "2026-11-27T12:00:00Z")
        merged, seen = retain_entity_samples(
            [self.entity_id],
            {},
            None,
            {self.entity_id: [reading]},
            poll_sequence=1,
            now=100.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        merged, _seen = retain_entity_samples(
            [self.entity_id],
            merged,
            seen,
            {},
            poll_sequence=2,
            now=100.0 + _RETAINED_SAMPLE_TTL.total_seconds() - 1,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged[self.entity_id] == [reading]

    def test_instance_change_replaces_instead_of_duplicating(self):
        """A capability gaining an instance must not leave two rival samples."""
        untagged = self._reading(21, "2026-11-27T12:00:00Z")
        tagged = {
            **self._reading(25, "2026-11-27T12:05:00Z"),
            "instance": "TemperatureSensor-1",
        }
        merged, _seen = retain_entity_samples(
            [self.entity_id],
            {self.entity_id: [untagged]},
            None,
            {self.entity_id: [tagged]},
            poll_sequence=2,
            now=100.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged[self.entity_id] == [tagged]

    def test_late_response_does_not_overwrite_a_newer_poll(self):
        """An older overlapping refresh must not win on arrival order."""
        newer = self._reading(25)
        older = self._reading(20)
        merged, seen = retain_entity_samples(
            [self.entity_id],
            {},
            None,
            {self.entity_id: [newer]},
            poll_sequence=2,
            now=1.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        merged, _seen = retain_entity_samples(
            [self.entity_id],
            merged,
            seen,
            {self.entity_id: [older]},
            poll_sequence=1,
            now=0.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged[self.entity_id] == [newer]

    def test_later_poll_wins_when_no_timestamp_is_available(self):
        """Without timestamps the poll that started later is authoritative."""
        newer = self._reading(19)
        merged, seen = retain_entity_samples(
            [self.entity_id],
            {},
            None,
            {self.entity_id: [self._reading(25)]},
            poll_sequence=2,
            now=1.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        merged, _seen = retain_entity_samples(
            [self.entity_id],
            merged,
            seen,
            {self.entity_id: [newer]},
            poll_sequence=3,
            now=5.0,
            ttl=_RETAINED_SAMPLE_TTL,
        )
        assert merged[self.entity_id] == [newer]
