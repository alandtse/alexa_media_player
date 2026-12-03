"""Tests for account-scoped GraphQL smart-home routing."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.alexa_media.alexa_entity import (
    get_entity_data,
    retain_entity_samples,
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
    """Include smart-home mappings only when control is enabled."""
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
    monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())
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


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_switch_records_only_accepted_power_before_refresh(monkeypatch, accepted):
    """Preserve accepted power while the coordinator still has an older sample."""
    login = SimpleNamespace(email="test")
    coordinator = MagicMock()
    sample = {
        "namespace": "Alexa.PowerController",
        "name": "powerState",
        "value": "OFF",
        "timeOfSample": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    }
    coordinator.data = {"plug": [sample]}
    entity = SmartSwitch(coordinator, login, {"id": "plug", "name": "Plug"})
    write = MagicMock()
    monkeypatch.setattr(entity, "schedule_update_ha_state", write)
    monkeypatch.setattr(
        AlexaAPI, "set_light_state_gql", AsyncMock(return_value=accepted)
    )
    legacy = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "set_light_state", legacy)

    async def refresh():
        assert entity.is_on is accepted
        assert (entity._requested_state_at is not None) is accepted
        assert write.call_count == int(accepted)

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh)
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "plug"}}],
        ),
    }
    entity.hass = SimpleNamespace(
        data={DATA_ALEXAMEDIA: {"accounts": {"test": account}}}
    )
    assert entity.is_on is False
    if accepted:
        await entity.async_turn_on()
        assert entity.is_on is True
        coordinator.data = {
            "plug": [
                {
                    **sample,
                    "timeOfSample": (
                        entity._requested_state_at + timedelta(milliseconds=1)
                    ).isoformat(),
                }
            ]
        }
        assert entity.is_on is False
    else:
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await entity.async_turn_on()
        assert entity.is_on is False
    coordinator.async_request_refresh.assert_awaited_once()
    legacy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("graphql", 204),
        ("graphql_refresh_raised", 204),
        ("graphql_rejected", 51),
        ("graphql_raised", 51),
        ("legacy", 204),
        ("legacy_rejected", 51),
        ("legacy_missing_confirmation", 51),
    ],
)
async def test_light_color_only_preserves_accepted_brightness(
    monkeypatch, route, expected
):
    """Keep the accepted brightness while the coordinator still reports 20%."""
    login = SimpleNamespace(email="test")
    rows = [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}]
    coordinator = MagicMock(async_request_refresh=AsyncMock())
    sample = {
        "namespace": "Alexa.BrightnessController",
        "name": "brightness",
        "value": 20,
    }
    coordinator.data = {"bulb": [sample]}
    entity = AlexaLight(
        coordinator,
        login,
        {
            "id": "bulb",
            "name": "Bulb",
            "brightness": True,
            "color": True,
            "color_temperature": False,
        },
    )
    use_legacy = route.startswith("legacy")
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, [] if use_legacy else rows),
    }
    entity.hass = SimpleNamespace(
        data={DATA_ALEXAMEDIA: {"accounts": {"test": account}}}
    )
    setter = AsyncMock(return_value=route != "graphql_rejected")
    if route == "graphql_raised":
        setter.side_effect = HomeAssistantError("GraphQL request failed")
    legacy_response = {
        "legacy": {"controlResponses": [{"code": "SUCCESS"}]},
        "legacy_rejected": {"controlResponses": [{"code": "FAILED"}]},
        "legacy_missing_confirmation": {},
    }
    legacy = AsyncMock(return_value=legacy_response.get(route))
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", setter)
    monkeypatch.setattr(AlexaAPI, "set_light_state", legacy)
    monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())

    assert entity.brightness == 51
    if route == "graphql_refresh_raised":
        coordinator.async_request_refresh.side_effect = RuntimeError(
            "Confirmation refresh failed"
        )
        with pytest.raises(RuntimeError, match="Confirmation refresh failed"):
            await entity.async_turn_on(brightness=204)
        coordinator.async_request_refresh.assert_awaited_once()
        coordinator.async_request_refresh.side_effect = None
    elif route in {"graphql_rejected", "graphql_raised"}:
        with pytest.raises(HomeAssistantError, match="confirm every|request failed"):
            await entity.async_turn_on(brightness=204)
    else:
        await entity.async_turn_on(brightness=204)
    assert entity.brightness == expected
    assert entity._requested_ha_brightness == (204 if expected == 204 else None)
    assert (entity._requested_brightness_at is not None) == (expected == 204)

    if use_legacy:
        setter.assert_not_awaited()
        assert legacy.await_args.kwargs["brightness"] == 80
        await entity.async_turn_on(hs_color=(0, 100))
        assert legacy.await_args.kwargs["brightness"] is None
    else:
        assert setter.await_args.kwargs["brightness"] == 80
        legacy.assert_not_awaited()

    account["control_endpoint_snapshot"] = (login, rows)
    setter.return_value = True
    setter.side_effect = None
    for hs_color in ((0, 100), (240, 100)):
        assert coordinator.data["bulb"][0]["value"] == 20
        await entity.async_turn_on(hs_color=hs_color)
        assert setter.await_args.kwargs["brightness"] is None
        assert setter.await_args.kwargs["color"][2] == expected / 255

    # A newer coordinator sample can supersede the accepted brightness.
    coordinator.data = {
        "bulb": [{**sample, "timeOfSample": datetime.now(timezone.utc).isoformat()}]
    }
    await entity.async_turn_on(hs_color=(0, 100))
    assert setter.await_args.kwargs["color"][2] == 0.2

    await entity.async_turn_on(brightness=153, hs_color=(0, 100))
    assert setter.await_args.kwargs["brightness"] == 60
    assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
@pytest.mark.parametrize("route", ["unmapped", "ambiguous", "rejected", "raised"])
async def test_control_does_not_retry_after_graphql(monkeypatch, cls, route):
    """Use Phoenix only when discovery has no mapping for the entity."""
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(async_request_refresh=AsyncMock())
    details = {
        "id": "device",
        "name": "Device",
        "brightness": False,
        "color": False,
        "color_temperature": False,
    }
    entity = cls(coordinator, login, details)
    endpoint_ids = {
        "unmapped": [],
        "ambiguous": ["first", "second"],
        "rejected": ["endpoint"],
        "raised": ["endpoint"],
    }[route]
    rows = [
        {"id": endpoint_id, "legacyAppliance": {"entityId": "device"}}
        for endpoint_id in endpoint_ids
    ]
    account = {"login_obj": login, "control_endpoint_snapshot": (login, rows)}
    entity.hass = SimpleNamespace(
        data={DATA_ALEXAMEDIA: {"accounts": {"test": account}}}
    )
    setter = AsyncMock(return_value=False)
    if route == "raised":
        setter.side_effect = HomeAssistantError("GraphQL request failed")
    legacy = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", setter)
    monkeypatch.setattr(AlexaAPI, "set_light_state", legacy)
    monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())

    if route == "unmapped":
        await entity.async_turn_off()
        setter.assert_not_awaited()
        assert legacy.await_args.args[:3] == (login, "device", False)
    elif route == "ambiguous":
        with pytest.raises(HomeAssistantError, match="multiple GraphQL endpoints"):
            await entity.async_turn_off()
        setter.assert_not_awaited()
        legacy.assert_not_awaited()
        coordinator.async_request_refresh.assert_not_awaited()
    else:
        with pytest.raises(HomeAssistantError, match="confirm every|request failed"):
            await entity.async_turn_off()
        setter.assert_awaited_once()
        legacy.assert_not_awaited()
        coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("timestamped", [False, True])
@pytest.mark.parametrize("rgb_first", [False, True])
def test_graphql_light_mode_follows_confirmed_transition(timestamped, rgb_first):
    """An omitted property from the old mode must not override confirmed state."""
    device = "bulb"
    color = {
        "namespace": "Alexa.ColorController",
        "name": "color",
        "value": {"hue": 0, "saturation": 1, "brightness": 0.5},
    }
    temperature = {
        "namespace": "Alexa.ColorTemperatureController",
        "name": "colorTemperatureInKelvin",
        "value": 2700,
    }
    first, second = (color, temperature) if rgb_first else (temperature, color)
    old_mode, new_mode = (
        (ColorMode.HS, ColorMode.COLOR_TEMP)
        if rgb_first
        else (ColorMode.COLOR_TEMP, ColorMode.HS)
    )
    if timestamped:
        first["timeOfSample"] = "2026-11-27T12:00:00Z"
        second["timeOfSample"] = "2026-11-27T12:00:01Z"

    coordinator = MagicMock()
    light = AlexaLight(
        coordinator,
        SimpleNamespace(email="test"),
        {
            "id": device,
            "name": "Bulb",
            "brightness": True,
            "color": True,
            "color_temperature": True,
        },
    )
    coordinator.data, observed = retain_entity_samples(
        [device],
        None,
        None,
        {device: [first]},
        poll_sequence=1,
        now=1,
        ttl=timedelta(minutes=1),
        graphql_light_ids={device},
    )
    assert light.color_mode == old_mode
    legacy_data, _ = retain_entity_samples(
        [device],
        coordinator.data,
        observed,
        {device: [second]},
        poll_sequence=2,
        now=2,
        ttl=timedelta(minutes=1),
    )
    assert legacy_data[device] == [first, second]
    coordinator.data, _ = retain_entity_samples(
        [device],
        coordinator.data,
        observed,
        {device: [second]},
        poll_sequence=2,
        now=2,
        ttl=timedelta(minutes=1),
        graphql_light_ids={device},
    )
    assert coordinator.data[device] == [second]
    assert light.color_mode == new_mode
