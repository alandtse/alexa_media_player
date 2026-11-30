"""Tests for account-scoped GraphQL smart-home routing."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.alexa_media.alexa_entity import (
    get_entity_data,
    sensor_polling_endpoints,
)
from custom_components.alexa_media.light import AlexaLight
from custom_components.alexa_media.smart_home_control import (
    DATA_ALEXAMEDIA,
    AlexaAPI,
    async_control_gql,
)
from custom_components.alexa_media.switch import SmartSwitch


def test_smart_home_mapping_opt_in():
    """Preserve the sensor-only path on published AlexaPy."""
    entities = {
        "light": [{"id": "bulb"}],
        "smart_switch": [{"id": "plug"}],
        "temperature": [{"id": "echo"}],
    }
    rows = [
        {"id": f"endpoint-{item}", "legacyAppliance": {"entityId": item}}
        for item in ("bulb", "plug", "echo")
    ]
    assert sensor_polling_endpoints(rows, entities) == rows[2:]
    assert sensor_polling_endpoints(rows, entities, include_controls=True) == rows


@pytest.mark.asyncio
async def test_graphql_control_and_reconciliation():
    """Always reconcile a confirmed or partially rejected operation."""
    login = SimpleNamespace(email="test")
    rows = [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}]
    refresh = AsyncMock()
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, rows),
        "confirm_refresh_debouncer": SimpleNamespace(async_call=refresh),
    }
    entity = SimpleNamespace(
        _login=login,
        alexa_entity_id="bulb",
        hass=SimpleNamespace(data={DATA_ALEXAMEDIA: {"accounts": {"test": account}}}),
    )
    with patch.object(AlexaAPI, "set_light_state_gql", None, create=True):
        assert (await async_control_gql(entity, False)) is False

    setter = AsyncMock(side_effect=[True, False])
    with patch.object(AlexaAPI, "set_light_state_gql", setter, create=True):
        assert await async_control_gql(entity, False, brightness=0)
        setter.assert_called_once_with(
            login, "bulb", False, endpoints=rows, brightness=0
        )

        try:
            await async_control_gql(entity, True)
        except HomeAssistantError:
            pass
        else:
            raise AssertionError("Alexa did not acknowledge the command")
        assert refresh.await_count == 2

        account["login_obj"] = SimpleNamespace(email="test")
        try:
            await async_control_gql(entity, True)
        except HomeAssistantError:
            pass
        else:
            raise AssertionError("A stale login must never control a device")
        assert setter.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "power", "kwargs", "payloads"),
    [
        ("switch", False, {}, {}),
        ("switch", True, {}, {}),
        ("light", True, {"brightness": 128}, {"setBrightness": {"brightness": 50}}),
        (
            "light",
            True,
            {"hs_color": (0, 100)},
            {
                "setColor": {
                    "color": {"hue": 0, "saturation": 1, "brightness": 51 / 255}
                }
            },
        ),
        (
            "light",
            True,
            {"color_temp_kelvin": 2700},
            {"setColorTemperature": {"colorTemperatureInKelvin": 2700}},
        ),
    ],
)
async def test_published_graphql_control_and_state_feedback(
    monkeypatch, kind, power, kwargs, payloads
):
    """Exercise actual AlexaPy serialization and decoding with mocked HTTP."""
    entity_id = "device"
    rows = [{"id": "endpoint", "legacyAppliance": {"entityId": entity_id}}]
    login = SimpleNamespace(email="test")
    coordinator = MagicMock()
    coordinator.data = {}
    details = {
        "id": entity_id,
        "name": "Device",
        "brightness": True,
        "color": True,
        "color_temperature": True,
    }
    cls = SmartSwitch if kind == "switch" else AlexaLight
    entity = cls(coordinator, login, details)
    commands = {}

    def reply(data):
        return MagicMock(status=200, json=AsyncMock(return_value={"data": data}))

    async def request(method, request_login, path, *, data):
        assert (method, request_login, path) == ("post", login, "/nexus/v1/graphql")
        if data["operationName"] == "getEndpointFeatures":
            assert data["variables"]["endpointIds"] == ["endpoint"]
            return reply(
                {
                    "listEndpoints": {
                        "endpoints": [
                            {
                                "endpointId": "endpoint",
                                "features": [
                                    {
                                        "properties": [
                                            {
                                                "__typename": "Power",
                                                "powerStateValue": (
                                                    "ON"
                                                    if power and commands
                                                    else "OFF"
                                                ),
                                            },
                                            {
                                                "__typename": "Brightness",
                                                "brightnessStateValue": (
                                                    50 if commands else 20
                                                ),
                                            },
                                            {
                                                "__typename": "Color",
                                                "colorStateValue": {
                                                    "hue": 0,
                                                    "saturation": 1,
                                                    "brightness": 0.5,
                                                },
                                            },
                                            {
                                                "__typename": "ColorTemperature",
                                                "colorTemperatureInKelvinStateValue": 2700,
                                            },
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                }
            )
        assert data["operationName"] == "setEndpointFeatures"
        ops = data["variables"]["setEndpointFeaturesInput"]["featureControlRequests"]
        assert all(op["endpointId"] == "endpoint" for op in ops)
        commands.update({op["featureOperationName"]: op.get("payload") for op in ops})
        return reply(
            {
                "setEndpointFeatures": {
                    "featureControlResponses": [{**op, "code": "SUCCESS"} for op in ops]
                }
            }
        )

    async def refresh():
        coordinator.data = await get_entity_data(login, [entity_id], endpoints=rows)

    debounce = AsyncMock(side_effect=refresh)
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, rows),
        "confirm_refresh_debouncer": SimpleNamespace(async_call=debounce),
    }
    entity.hass = SimpleNamespace(
        data={DATA_ALEXAMEDIA: {"accounts": {"test": account}}}
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    legacy = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "set_light_state", legacy)
    await refresh()
    assert entity.is_on is False
    if power:
        await entity.async_turn_on(**kwargs)
    else:
        await entity.async_turn_off()
    assert commands == {"turnOn" if power else "turnOff": None, **payloads}
    assert entity.is_on is power
    debounce.assert_awaited_once()
    legacy.assert_not_awaited()
    if kind == "light":
        assert type(entity.brightness) is int
        assert entity.brightness == 128
        assert entity.hs_color == (0, 100)
        assert entity.color_temp_kelvin == 2700
