"""Tests for account-scoped GraphQL smart-home routing."""

import asyncio
from datetime import datetime, timedelta, timezone
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun import freeze_time
from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.alexa_media import (
    _publish_graphql_discovery,
    light as light_module,
)
from custom_components.alexa_media.alexa_entity import (
    _RETAINED_SAMPLE_TTL,
    get_entity_data,
    retain_entity_samples,
    sensor_polling_endpoints,
)
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.discovery_routing import (
    discovery_routing,
    invalidate_discovery_authentication,
)
from custom_components.alexa_media.light import AlexaLight, alexa_brightness_to_ha
from custom_components.alexa_media.smart_home_control import AlexaAPI, async_control_gql
from custom_components.alexa_media.switch import SmartSwitch


def _hass_for_account(account):
    """Represent a config-entry runtime while retaining the test's dictionary."""
    entry = SimpleNamespace(
        data={"email": "test", "url": "amazon.com"}, runtime_data=account
    )
    return SimpleNamespace(
        data={DATA_ALEXAMEDIA: {}},
        config_entries=SimpleNamespace(async_entries=lambda _domain: [entry]),
        test_entry=entry,
    )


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
        hass=_hass_for_account(account),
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
            confirming_temp = "setColorTemperature" in commands
            confirmation = (
                {
                    "timeOfSample": (
                        datetime.now(timezone.utc) + timedelta(seconds=1)
                    ).isoformat()
                }
                if commands
                else {}
            )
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
                                                    if not power and commands
                                                    else "OFF"
                                                ),
                                                **confirmation,
                                            },
                                            {
                                                "__typename": "Brightness",
                                                "brightnessStateValue": (
                                                    60 if commands else 20
                                                ),
                                                **confirmation,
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
                                                "colorTemperatureInKelvinStateValue": (
                                                    4000 if confirming_temp else 2700
                                                ),
                                                **(
                                                    {
                                                        "timeOfSample": (
                                                            datetime.now(timezone.utc)
                                                            + timedelta(seconds=1)
                                                        ).isoformat()
                                                    }
                                                    if confirming_temp
                                                    else {}
                                                ),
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
    entity.hass = _hass_for_account(account)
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
    assert entity.is_on is not power
    debounce.assert_awaited_once()
    legacy.assert_not_awaited()
    if kind == "light":
        assert type(entity.brightness) is int
        assert entity.brightness == 153
        if "color_temp_kelvin" in kwargs:
            assert entity.hs_color is None
            assert entity.color_mode == ColorMode.COLOR_TEMP
            assert entity.color_temp_kelvin == 4000
        else:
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

    during_refresh = []

    async def refresh():
        during_refresh.append(
            (entity.is_on, entity._requested_state_at, write.call_count)
        )

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh)
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "plug"}}],
        ),
    }
    entity.hass = _hass_for_account(account)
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
    assert len(during_refresh) == 1
    state, requested_at, count = during_refresh[0]
    assert state is accepted
    assert (requested_at is not None) is accepted
    assert count == int(accepted)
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
        ("legacy_missing_confirmation", 204),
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
    entity.hass = _hass_for_account(account)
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
    elif route in {"graphql_rejected", "graphql_raised", "legacy_rejected"}:
        with pytest.raises(
            HomeAssistantError, match="confirm every|request failed|did not accept"
        ):
            await entity.async_turn_on(brightness=204)
    else:
        await entity.async_turn_on(brightness=204)
    assert entity.brightness == expected
    assert entity._requested_ha_brightness == (204 if expected == 204 else None)
    assert (entity._requested_brightness_at is not None) == (expected == 204)

    if use_legacy:
        setter.assert_not_awaited()
        assert legacy.await_args.kwargs["brightness"] == 80
        if route == "legacy_rejected":
            with pytest.raises(HomeAssistantError, match="did not accept"):
                await entity.async_turn_on(hs_color=(0, 100))
        else:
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
@pytest.mark.parametrize(
    ("power_on", "kwargs", "expected_hs", "expected_kelvin", "expected_brightness"),
    [
        (True, {}, (0, 100), 2700, 128),
        (False, {}, (0, 100), 2700, 128),
        (True, {"hs_color": (240, 100)}, (240, 100), 2700, 128),
        (True, {"color_temp_kelvin": 2200}, None, 2200, 128),
        (True, {"brightness": 204}, (0, 100), 2700, 204),
    ],
    ids=["on", "off", "hs", "color-temperature", "brightness"],
)
@pytest.mark.parametrize(
    "outcome", ["graphql", "refresh_error", "phoenix", "rejected", "raised"]
)
async def test_light_requested_state_after_write(
    monkeypatch,
    power_on,
    kwargs,
    expected_hs,
    expected_kelvin,
    expected_brightness,
    outcome,
):
    """Publish accepted state before refresh and reconcile with newer samples."""
    login = SimpleNamespace(email="test")
    coordinator = MagicMock()
    entity = AlexaLight(
        coordinator,
        login,
        {
            "id": "bulb",
            "name": "Bulb",
            "brightness": True,
            "color": True,
            "color_temperature": True,
        },
    )
    use_phoenix = outcome == "phoenix"
    endpoints = [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}]
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, [] if use_phoenix else endpoints),
    }
    entity.hass = _hass_for_account(account)
    old_request = datetime.now(timezone.utc) - timedelta(seconds=2)
    entity._requested_state_at = old_request
    entity._requested_color_at = old_request
    entity._requested_power = not power_on
    entity._requested_hs = (0, 100)
    entity._requested_kelvin = 2700
    entity._requested_ha_brightness = 51
    entity._requested_brightness_at = old_request

    def samples(at, power, hue, kelvin, brightness):
        return [
            {
                "namespace": namespace,
                "name": name,
                "value": value,
                "timeOfSample": at.isoformat(),
            }
            for namespace, name, value in (
                ("Alexa.PowerController", "powerState", power),
                ("Alexa.ColorController", "color", {"hue": hue, "saturation": 1}),
                (
                    "Alexa.ColorTemperatureController",
                    "colorTemperatureInKelvin",
                    kelvin,
                ),
                ("Alexa.BrightnessController", "brightness", brightness),
            )
        ]

    old_sample = old_request - timedelta(seconds=1)
    coordinator.data = {"bulb": samples(old_sample, not power_on, 120, 6500, 20)}
    # This brightness is newer than the preceding brightness write, but older
    # than the command under test. Only another brightness write can mask it.
    coordinator.data["bulb"][-1]["value"] = 50
    coordinator.data["bulb"][-1]["timeOfSample"] = (
        old_request + timedelta(seconds=1)
    ).isoformat()
    publish = MagicMock()
    monkeypatch.setattr(entity, "schedule_update_ha_state", publish)
    dispatch_times = []

    async def set_graphql(*args, **kwargs):
        dispatch_times.append(datetime.now(timezone.utc))
        if outcome == "raised":
            raise HomeAssistantError("Setter failed")
        return outcome != "rejected"

    def assert_accepted_state():
        assert entity.is_on is power_on
        assert entity.hs_color == expected_hs
        assert entity.color_temp_kelvin == expected_kelvin
        assert entity.brightness == expected_brightness
        assert entity.color_mode == (
            ColorMode.COLOR_TEMP if expected_hs is None else ColorMode.HS
        )
        assert entity._requested_state_at > old_request
        writes_brightness = "brightness" in kwargs or (
            "hs_color" in kwargs and not use_phoenix
        )
        assert entity._requested_brightness_at == (
            entity._requested_state_at if writes_brightness else old_request
        )
        assert entity._requested_ha_brightness == kwargs.get(
            "brightness", 128 if writes_brightness else 51
        )
        publish.assert_called_once_with()

    async def refresh():
        if outcome in {"graphql", "refresh_error", "phoenix"}:
            assert_accepted_state()
        if outcome == "refresh_error":
            raise RuntimeError("Refresh failed")

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh)
    if use_phoenix:
        account["confirm_refresh_debouncer"] = SimpleNamespace(
            async_call=AsyncMock(side_effect=refresh)
        )
    graphql = AsyncMock(side_effect=set_graphql)
    phoenix = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", graphql)
    monkeypatch.setattr(AlexaAPI, "set_light_state", phoenix)

    async def write():
        if power_on:
            await entity.async_turn_on(**kwargs)
        else:
            await entity.async_turn_off()

    if outcome in {"rejected", "raised"}:
        state_fields = (
            "_requested_color_at",
            "_color_requested_monotonic",
            "_color_before_request",
            "_brightness_before_request",
            "_color_brightness",
            "_color_brightness_observation",
            "_brightness_requested_monotonic",
            "_observed_brightness",
            "_observed_hs",
            "_observed_kelvin",
        )
        before = {field: getattr(entity, field) for field in state_fields}
        with pytest.raises(HomeAssistantError, match="confirm every|Setter failed"):
            await write()
        assert entity._requested_color_at == old_request
        assert {field: getattr(entity, field) for field in state_fields} == before
        assert entity._requested_power is not power_on
        assert entity._requested_hs == (0, 100)
        assert entity._requested_kelvin == 2700
        assert entity._requested_ha_brightness == 51
        assert (
            entity._requested_state_at == entity._requested_brightness_at == old_request
        )
        publish.assert_not_called()
        phoenix.assert_not_awaited()
        return
    if outcome == "refresh_error":
        with pytest.raises(RuntimeError, match="Refresh failed"):
            await write()
    else:
        await write()
    assert_accepted_state()
    if use_phoenix:
        phoenix.assert_awaited_once()
        graphql.assert_not_awaited()
        account["confirm_refresh_debouncer"].async_call.assert_awaited_once()
    else:
        phoenix.assert_not_awaited()
        graphql.assert_awaited_once()
        coordinator.async_request_refresh.assert_awaited_once()
        assert entity._requested_state_at <= dispatch_times[0]

    newer = entity._requested_state_at + timedelta(seconds=1)
    coordinator.data = {"bulb": samples(newer, not power_on, 120, 6500, 60)}
    assert entity.is_on is not power_on
    assert entity.hs_color == (120, 100)
    assert entity.color_temp_kelvin == 6500
    assert entity.brightness == 153


@pytest.fixture
def graph_ql_light(monkeypatch):
    """Provide a mapped light with successful control and manual readback."""
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    light = AlexaLight(
        coordinator,
        login,
        {
            "id": "bulb",
            "name": "Bulb",
            "brightness": True,
            "color": True,
            "color_temperature": True,
        },
    )
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}],
        ),
    }
    light.hass = _hass_for_account(account)
    coordinator.entity_sample_observations = {}
    coordinator.light_brightness_observations = {}
    coordinator.light_color_observations = {}
    setter = AsyncMock(return_value=True)
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", setter)
    monkeypatch.setattr(light, "schedule_update_ha_state", MagicMock())
    monkeypatch.setattr(light, "async_write_ha_state", MagicMock())
    return light, setter


def _light_sample(namespace, name, value, *, timestamped=True):
    sample = {"namespace": f"Alexa.{namespace}Controller", "name": name, "value": value}
    if timestamped:
        sample["timeOfSample"] = datetime.now(timezone.utc).isoformat()
    return sample


def _publish_brightness_poll(light, samples, sequence, started):
    """Use the production merge and its metadata when publishing mocked polls."""
    coordinator = light.coordinator
    coordinator.data, coordinator.entity_sample_observations = retain_entity_samples(
        ["bulb"],
        coordinator.data,
        coordinator.entity_sample_observations,
        {"bulb": samples},
        poll_sequence=sequence,
        now=started,
        ttl=_RETAINED_SAMPLE_TTL,
        graphql_light_ids={"bulb"},
        light_brightness_observations=coordinator.light_brightness_observations,
        light_color_observations=coordinator.light_color_observations,
        graphql_light_color_properties={
            "bulb": {
                name
                for mode, name in (
                    (ColorMode.HS, "color"),
                    (ColorMode.COLOR_TEMP, "colorTemperatureInKelvin"),
                )
                if mode in light.supported_color_modes
            }
        },
    )
    light._handle_coordinator_update()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [120, "60", True, float("nan"), float("inf"), None])
async def test_invalid_graphql_brightness_preserves_last_valid_readback(
    graph_ql_light, invalid
):
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        await light.async_turn_on(brightness=204)
        clock.tick(timedelta(seconds=1))
        valid = _light_sample("Brightness", "brightness", 60)
        started = light_module.monotonic()
        _publish_brightness_poll(light, [valid], 1, started)
        assert light.brightness == 153
        clock.tick(timedelta(seconds=1))
        malformed = _light_sample("Brightness", "brightness", invalid)
        _publish_brightness_poll(light, [malformed], 2, light_module.monotonic())
        key = ("bulb", ("Alexa.BrightnessController", "brightness", None))
        assert light.coordinator.data["bulb"][0] is valid
        assert light.coordinator.entity_sample_observations[key] == (started, 1)
        assert light.brightness == 153

        clock.tick(timedelta(seconds=1))
        zero = _light_sample("Brightness", "brightness", 0)
        _publish_brightness_poll(light, [zero], 3, light_module.monotonic())
        assert light.brightness == 0
        assert light.coordinator.data["bulb"][0] is zero


def test_invalid_graphql_brightness_does_not_extend_retention():
    valid = {
        "namespace": "Alexa.BrightnessController",
        "name": "brightness",
        "value": 60,
    }
    invalid = {**valid, "value": 120}
    last_seen = {
        (entity_id, ("Alexa.BrightnessController", "brightness", None)): (0, 1)
        for entity_id in ("bulb", "phoenix")
    }
    merged, observed = retain_entity_samples(
        ["bulb", "phoenix"],
        {"bulb": [valid], "phoenix": [valid]},
        last_seen,
        {"bulb": [invalid], "phoenix": [invalid]},
        poll_sequence=2,
        now=8,
        ttl=timedelta(seconds=10),
        graphql_light_ids={"bulb"},
    )
    assert merged == {"bulb": [valid], "phoenix": [invalid]}
    assert observed[("bulb", ("Alexa.BrightnessController", "brightness", None))] == (
        0,
        1,
    )
    merged, observed = retain_entity_samples(
        ["bulb", "phoenix"],
        merged,
        observed,
        {"bulb": [invalid]},
        poll_sequence=3,
        now=11,
        ttl=timedelta(seconds=10),
        graphql_light_ids={"bulb"},
    )
    assert merged == {"phoenix": [invalid]}
    assert all(entity_id != "bulb" for entity_id, _ in observed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("percent", "display"), [(0, 0), (10, 26), (30, 76), (50, 128), (100, 255)]
)
async def test_color_payload_uses_unquantized_alexa_brightness(
    graph_ql_light, percent, display
):
    light, setter = graph_ql_light
    sample = _light_sample("Brightness", "brightness", percent)
    _publish_brightness_poll(light, [sample], 1, light_module.monotonic())
    assert light.brightness == display
    await light.async_turn_on(hs_color=(120, 100))
    assert setter.await_args.kwargs["color"][2] == percent / 100
    await light.async_turn_on(hs_color=(120, 100), brightness=153)
    assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dedicated_poll", "nested_poll", "expected"),
    [(1, 2, 0.7), (2, 1, 0.2), (1, 1, 0.2)],
)
async def test_equal_device_timestamps_use_poll_sequence_before_source(
    graph_ql_light, dedicated_poll, nested_poll, expected
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True):
        dedicated = _light_sample("Brightness", "brightness", 20)
        nested = _light_sample("Color", "color", {"brightness": 0.7})
        if dedicated_poll == nested_poll:
            _publish_brightness_poll(
                light, [nested, dedicated], 1, light_module.monotonic()
            )
        else:
            for sequence, sample in (
                (dedicated_poll, dedicated),
                (nested_poll, nested),
            ):
                _publish_brightness_poll(
                    light, [sample], sequence, light_module.monotonic()
                )
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == expected


@pytest.mark.parametrize("include_controls", [False, True])
def test_discovery_publishes_one_account_snapshot(include_controls):
    login, other_login = object(), object()
    account = {"control_endpoint_snapshot": (other_login, [])}
    other = {"control_endpoint_snapshot": (other_login, [])}
    rows = [
        {"id": entity_id, "legacyAppliance": {"entityId": entity_id}}
        for entity_id in ("bulb", "sensor", "unknown")
    ]
    endpoints, light_ids = _publish_graphql_discovery(
        account,
        login,
        rows,
        {"light": [{"id": "bulb"}], "temperature": [{"id": "sensor"}]},
        include_controls=include_controls,
    )
    assert endpoints == (rows[:2] if include_controls else [rows[1]])
    assert light_ids == ({"bulb"} if include_controls else set())
    assert account["control_endpoint_snapshot"][0] is login
    assert account["control_endpoint_snapshot"][1] == endpoints
    assert other["control_endpoint_snapshot"] == (other_login, [])


@pytest.mark.asyncio
async def test_ambiguous_controls_use_phoenix_readback_but_reject_writes(monkeypatch):
    login = SimpleNamespace(email="test")
    account = {"login_obj": login}
    entities = {
        "light": [{"id": "bulb"}, {"id": "unique"}, {"id": "unmapped"}],
        "smart_switch": [{"id": "plug"}],
        "temperature": [{"id": "sensor"}],
    }
    rows = [
        {"id": endpoint, "legacyAppliance": {"entityId": entity_id}}
        for entity_id, endpoint in (
            ("bulb", "bulb-on"),
            ("bulb", "bulb-off"),
            ("plug", "plug-on"),
            ("plug", "plug-off"),
            ("unique", "single"),
            ("unique", "single"),
            ("sensor", "sensor-endpoint"),
        )
    ]
    endpoints, light_ids = _publish_graphql_discovery(
        account,
        login,
        rows,
        entities,
        include_controls=True,
    )
    assert light_ids == {"unique"}
    assert endpoints == [rows[4], rows[6]]
    assert account["control_endpoint_snapshot"] == (login, rows)
    off = {"namespace": "Alexa.PowerController", "name": "powerState", "value": "OFF"}
    on = {**off, "value": "ON"}
    phoenix_reads = {entity_id: [off] for entity_id in ("bulb", "plug", "unmapped")}

    async def gql_read(login_obj, entity_ids, *, endpoints):
        return {
            entity_id: [
                off if row["id"].endswith("-off") else on
                for row in endpoints
                if row["legacyAppliance"]["entityId"] == entity_id
            ]
            for entity_id in entity_ids
        }

    with (
        patch.object(AlexaAPI, "get_entity_state_gql", side_effect=gql_read) as gql,
        patch(
            "custom_components.alexa_media.alexa_entity._get_legacy_entity_data",
            AsyncMock(return_value=phoenix_reads),
        ) as phoenix,
    ):
        polled = await get_entity_data(
            login,
            ["bulb", "plug", "unmapped", "unique", "sensor"],
            endpoints=endpoints,
        )
    gql.assert_awaited_once_with(login, ["unique", "sensor"], endpoints=endpoints)
    phoenix.assert_awaited_once_with(login, ["bulb", "plug", "unmapped"])
    assert polled == {**phoenix_reads, "unique": [on], "sensor": [on]}

    coordinator = MagicMock(data=polled, async_request_refresh=AsyncMock())
    hass = _hass_for_account(account)
    setter = AsyncMock(return_value=True)
    phoenix_write = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", setter)
    monkeypatch.setattr(AlexaAPI, "set_light_state", phoenix_write)
    for entity_id, cls in (
        ("bulb", AlexaLight),
        ("plug", SmartSwitch),
        ("unique", AlexaLight),
        ("unmapped", AlexaLight),
    ):
        entity = cls(
            coordinator,
            login,
            {
                "id": entity_id,
                "name": entity_id,
                "brightness": True,
                "color": True,
                "color_temperature": True,
            },
        )
        entity.hass = hass
        monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())
        if entity_id in {"bulb", "plug"}:
            with pytest.raises(HomeAssistantError, match="multiple GraphQL endpoints"):
                await entity.async_turn_on()
            setter.assert_not_awaited()
            phoenix_write.assert_not_awaited()
        else:
            await entity.async_turn_on()
    setter.assert_awaited_once()
    assert setter.await_args.args[1] == "unique"
    phoenix_write.assert_awaited_once()
    assert phoenix_write.await_args.args[1] == "unmapped"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_hs", [False, True])
async def test_power_only_observed_color_yields_to_external_mode(
    graph_ql_light, first_hs
):
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        color = _light_sample("Color", "color", {"hue": 120, "saturation": 1})
        temperature = _light_sample(
            "ColorTemperature", "colorTemperatureInKelvin", 4000
        )
        first, second = (color, temperature) if first_hs else (temperature, color)
        _publish_brightness_poll(light, [first], 1, light_module.monotonic())
        await light.async_turn_on()
        light.coordinator.data = {}
        initial_mode = ColorMode.HS if first_hs else ColorMode.COLOR_TEMP
        assert light.color_mode == initial_mode
        clock.tick(timedelta(seconds=1))
        _publish_brightness_poll(light, [second], 2, light_module.monotonic())
        expected = (None, 4000) if first_hs else ((120, 100), None)
        assert (light.hs_color, light.color_temp_kelvin) == expected
        light.coordinator.data = {}
        assert (light.hs_color, light.color_temp_kelvin) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (50, 128),
        (100, 255),
        (-1, None),
        (120, None),
        ("50", None),
        (True, None),
        (None, None),
        (float("nan"), None),
        (float("inf"), None),
        ({}, None),
    ],
)
def test_alexa_brightness_conversion_validates_readback(value, expected):
    assert alexa_brightness_to_ha(value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [None, "observed", "requested"])
@pytest.mark.parametrize("invalid", [120, True, "40", float("nan"), -1, float("inf")])
async def test_invalid_device_brightness_uses_display_fallback(
    graph_ql_light, fallback, invalid
):
    light, _ = graph_ql_light
    expected = None
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        if fallback == "observed":
            light.coordinator.data = {
                "bulb": [_light_sample("Brightness", "brightness", 40)]
            }
            await light.async_turn_on()
            expected = 102
        elif fallback == "requested":
            await light.async_turn_on(brightness=204)
            expected = 204
        clock.tick(timedelta(seconds=1))
        light.coordinator.data = {
            "bulb": [_light_sample("Brightness", "brightness", invalid)]
        }
        assert light.brightness == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [0, 0.2])
async def test_nested_brightness_survives_mode_pruning(graph_ql_light, level):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        color = _light_sample(
            "Color", "color", {"hue": 120, "saturation": 1, "brightness": level}
        )
        clock.tick(timedelta(seconds=1))
        temperature = _light_sample(
            "ColorTemperature", "colorTemperatureInKelvin", 4000
        )
        start = light_module.monotonic()
        _publish_brightness_poll(light, [color, temperature], 1, start)
        assert light.coordinator.data == {"bulb": [temperature]}
        nested, seen = light.coordinator.light_brightness_observations["bulb"][
            (True, True, 1)
        ]
        assert nested is color
        assert seen == (start, 1)
        assert light.hs_color is None
        assert light.brightness == round(level * 255)
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == level
        if level:
            clock.tick(timedelta(seconds=1))
            dedicated = _light_sample("Brightness", "brightness", 60)
            _publish_brightness_poll(light, [dedicated], 2, light_module.monotonic())
            await light.async_turn_on(hs_color=(120, 100))
            assert setter.await_args.kwargs["color"][2] == 0.6
            await light.async_turn_on(hs_color=(120, 100), brightness=204)
            assert setter.await_args.kwargs["color"][2] == 0.8
        else:
            # An accepted colour command sent zero; preserve it beyond raw
            # observation expiry just as for an explicit brightness write.
            clock.tick(_RETAINED_SAMPLE_TTL + timedelta(seconds=1))
            _publish_brightness_poll(light, [], 2, light_module.monotonic())
            assert light.coordinator.light_brightness_observations == {}
            assert light.brightness == 0
            await light.async_turn_on(hs_color=(120, 100))
            assert setter.await_args.kwargs["color"][2] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_order", list(permutations((1, 2, 3))))
async def test_brightness_candidates_cannot_eliminate_a_fresher_candidate(
    graph_ql_light, completion_order
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        dedicated = _light_sample("Brightness", "brightness", 20)
        clock.tick(timedelta(seconds=10))
        confirmed = _light_sample("Color", "color", {"brightness": 0.5})
        untimestamped = _light_sample(
            "Color", "color", {"brightness": 0.6}, timestamped=False
        )
        start = light_module.monotonic()
        polls = {1: confirmed, 2: untimestamped, 3: dedicated}
        for sequence in completion_order:
            _publish_brightness_poll(
                light, [polls[sequence]], sequence, start + sequence
            )
        assert light.brightness == 153
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6
        data = light.coordinator.data
        observations = light.coordinator.light_brightness_observations
        light.coordinator.data = {}
        light.coordinator.light_brightness_observations = {}
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6
        light.coordinator.data = data
        light.coordinator.light_brightness_observations = observations
        # Neither an older retained reading nor expiry can undo the accepted
        # colour command's transmitted brightness.
        clock.tick(_RETAINED_SAMPLE_TTL + timedelta(seconds=2))
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
async def test_expiring_unaccepted_brightness_reselects_remaining_candidate(
    graph_ql_light,
):
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        dedicated = _light_sample("Brightness", "brightness", 20)
        clock.tick(timedelta(seconds=1))
        confirmed = _light_sample("Color", "color", {"brightness": 0.5})
        _publish_brightness_poll(light, [confirmed], 1, light_module.monotonic())
        clock.tick(timedelta(seconds=1))
        nested = _light_sample("Color", "color", {"brightness": 0.6}, timestamped=False)
        _publish_brightness_poll(light, [nested], 2, light_module.monotonic())
        clock.tick(timedelta(seconds=1))
        _publish_brightness_poll(light, [dedicated], 3, light_module.monotonic())
        assert light.brightness == 153
        clock.tick(_RETAINED_SAMPLE_TTL - timedelta(seconds=1))
        assert light.brightness == 51


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_order", [(2, 3), (3, 2)])
@pytest.mark.parametrize("nested", [False, True])
async def test_same_source_alternative_outlives_preferred_light_sample(
    graph_ql_light, completion_order, nested
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:

        def sample(level, hue):
            if nested:
                return _light_sample(
                    "Color",
                    "color",
                    {"hue": hue, "saturation": 1, "brightness": level / 100},
                )
            return _light_sample("Brightness", "brightness", level)

        preferred = sample(20, 0)
        alternative = sample(60, 120)
        alternative["timeOfSample"] = (
            datetime.now(timezone.utc) - timedelta(seconds=10)
        ).isoformat()
        start = light_module.monotonic()
        _publish_brightness_poll(light, [preferred], 1, start)
        clock.tick(_RETAINED_SAMPLE_TTL - timedelta(seconds=1))
        second = light_module.monotonic()
        clock.tick(timedelta(seconds=2))
        third = light_module.monotonic()
        polls = {2: ([alternative], second), 3: ([], third)}
        for sequence in completion_order:
            samples, started = polls[sequence]
            _publish_brightness_poll(light, samples, sequence, started)
        assert light.brightness == 153
        if nested:
            assert light.coordinator.data == {"bulb": [alternative]}
            assert light.hs_color == (120, 100)
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
async def test_postwrite_untimestamped_brightness_supersedes_during_display_ttl(
    graph_ql_light,
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        started = light_module.monotonic()
        clock.tick(timedelta(seconds=1))
        await light.async_turn_on(brightness=204)
        clock.tick(timedelta(seconds=1))
        delayed = _light_sample("Brightness", "brightness", 20, timestamped=False)
        _publish_brightness_poll(light, [delayed], 1, started)
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.8
        clock.tick(timedelta(seconds=1))
        fresh = _light_sample("Color", "color", {"brightness": 0.6}, timestamped=False)
        _publish_brightness_poll(light, [fresh], 2, light_module.monotonic())
        assert light.brightness == 153
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize("request_hs", [True, False])
async def test_color_poll_start_protects_accepted_mode(graph_ql_light, request_hs):
    light, _ = graph_ql_light
    requested = ColorMode.HS if request_hs else ColorMode.COLOR_TEMP
    external = ColorMode.COLOR_TEMP if request_hs else ColorMode.HS
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        started = light_module.monotonic()
        clock.tick(timedelta(seconds=1))
        if request_hs:
            await light.async_turn_on(hs_color=(120, 100), brightness=153)
            sample = _light_sample(
                "ColorTemperature", "colorTemperatureInKelvin", 4000, timestamped=False
            )
        else:
            await light.async_turn_on(color_temp_kelvin=2700)
            sample = _light_sample(
                "Color", "color", {"hue": 120, "saturation": 1}, timestamped=False
            )
        cutoff = light._color_requested_monotonic
        clock.tick(timedelta(seconds=16))
        _publish_brightness_poll(light, [sample], 1, started)
        assert light.color_mode == requested
        light.coordinator.data = {}
        assert light.color_mode == requested
        _publish_brightness_poll(light, [{**sample}], 2, light_module.monotonic())
        await light.async_turn_off()
        await light.async_turn_on(brightness=102)
        assert light._color_requested_monotonic == cutoff
        assert light.color_mode == external


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "dedicated_timestamp",
        "nested_timestamp",
        "dedicated_poll",
        "nested_poll",
        "expected",
    ),
    [
        (True, False, 1, 2, 0.7),
        (False, True, 2, 1, 0.2),
        (False, True, 1, 2, 0.7),
        (True, False, 2, 1, 0.2),
        (True, False, 1, 1, 0.2),
        (False, True, 1, 1, 0.2),
        (True, True, 2, 1, 0.7),
    ],
)
async def test_color_brightness_reconciles_poll_observations(
    graph_ql_light,
    dedicated_timestamp,
    nested_timestamp,
    dedicated_poll,
    nested_poll,
    expected,
):
    light, setter = graph_ql_light
    light.coordinator.entity_sample_observations = {}
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        dedicated = _light_sample(
            "Brightness", "brightness", 20, timestamped=dedicated_timestamp
        )
        clock.tick(timedelta(seconds=1))
        nested = _light_sample(
            "Color", "color", {"brightness": 0.7}, timestamped=nested_timestamp
        )
        started = light_module.monotonic()
        if dedicated_poll == nested_poll:
            _publish_brightness_poll(light, [dedicated, nested], 1, started)
        else:
            # The earlier-started poll finishes last and omits the other property.
            samples = {dedicated_poll: dedicated, nested_poll: nested}
            _publish_brightness_poll(light, [samples[2]], 2, started + 1)
            _publish_brightness_poll(light, [samples[1]], 1, started)
        assert light.brightness == round(expected * 255)
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == expected
        light.coordinator.data = {}
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == expected


@pytest.mark.asyncio
async def test_color_brightness_rejects_late_prewrite_observations(graph_ql_light):
    light, setter = graph_ql_light
    light.coordinator.entity_sample_observations = {}
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        first_poll_started = light_module.monotonic()
        stale = _light_sample("Brightness", "brightness", 20)
        clock.tick(timedelta(seconds=1))
        await light.async_turn_on(brightness=204)
        clock.tick(timedelta(seconds=17))
        slow = _light_sample("Color", "color", {"brightness": 0.2}, timestamped=False)
        _publish_brightness_poll(light, [slow], 1, first_poll_started)
        _publish_brightness_poll(light, [stale], 2, light_module.monotonic())
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.8
        clock.tick(timedelta(seconds=1))
        newer = _light_sample("Color", "color", {"brightness": 0.6}, timestamped=False)
        _publish_brightness_poll(light, [newer], 3, light_module.monotonic())
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6
        light.coordinator.data = {"bulb": [stale]}
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamped", [True, False])
@pytest.mark.parametrize("accepted", [True, False])
async def test_inferred_color_brightness_establishes_cutoff(
    graph_ql_light, timestamped, accepted
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        initial = _light_sample("Brightness", "brightness", 20)
        _publish_brightness_poll(light, [initial], 1, light_module.monotonic())
        clock.tick(timedelta(seconds=1))
        started = light_module.monotonic()
        delayed = _light_sample("Brightness", "brightness", 80, timestamped=timestamped)
        clock.tick(timedelta(seconds=1))
        setter.return_value = accepted
        if accepted:
            await light.async_turn_on(hs_color=(120, 100))
            assert light._requested_brightness_at is not None
            assert light._requested_ha_brightness == 51
        else:
            with pytest.raises(HomeAssistantError, match="confirm every"):
                await light.async_turn_on(hs_color=(120, 100))
            assert light._requested_brightness_at is None
            assert light._requested_ha_brightness is None
        assert setter.await_args.kwargs["color"][2] == 0.2
        clock.tick(timedelta(seconds=1))
        _publish_brightness_poll(light, [delayed], 2, started)
        expected = 0.2 if accepted else 0.8
        assert light.brightness == round(expected * 255)
        setter.return_value = True
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == expected
        clock.tick(timedelta(seconds=1))
        fresh = _light_sample(
            "Color", "color", {"brightness": 0.6}, timestamped=timestamped
        )
        _publish_brightness_poll(light, [fresh], 3, light_module.monotonic())
        assert light.brightness == 153
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamped", [True, False])
async def test_inferred_color_brightness_accepts_poll_during_write(
    graph_ql_light, timestamped
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        initial = _light_sample("Brightness", "brightness", 20)
        _publish_brightness_poll(light, [initial], 1, light_module.monotonic())
        clock.tick(timedelta(seconds=1))

        async def dispatch(*args, **kwargs):
            clock.tick(timedelta(seconds=1))
            fresh = _light_sample(
                "Brightness", "brightness", 60, timestamped=timestamped
            )
            _publish_brightness_poll(light, [fresh], 2, light_module.monotonic())
            return True

        setter.side_effect = dispatch
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.2
        assert light.brightness == 153
        setter.side_effect = None
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
async def test_unaccepted_nested_brightness_expires(graph_ql_light):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        nested = _light_sample("Color", "color", {"brightness": 0})
        _publish_brightness_poll(light, [nested], 1, light_module.monotonic())
        assert light.brightness == 0
        clock.tick(_RETAINED_SAMPLE_TTL + timedelta(seconds=1))
        _publish_brightness_poll(light, [], 2, light_module.monotonic())
        assert light.brightness is None
        with pytest.raises(HomeAssistantError, match="known or explicit brightness"):
            await light.async_turn_on(hs_color=(120, 100))
        setter.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_class", [AlexaLight, SmartSwitch])
@pytest.mark.parametrize("dispatch", ["reject", "raise", "accepted", "cancel"])
async def test_graphql_dispatch_error_survives_failed_confirmation(
    entity_class, dispatch, monkeypatch, caplog
):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={})
    entity = entity_class(
        coordinator,
        login,
        {
            "id": "bulb",
            "name": "Bulb",
            "brightness": True,
            "color": True,
            "color_temperature": True,
        },
    )
    entity.entity_id = (
        "light.review_bulb" if entity_class is AlexaLight else "switch.review_plug"
    )
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}],
        ),
    }
    entity.hass = _hass_for_account(account)
    monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())
    refresh_error = RuntimeError("confirmation failure for test-account@example.com")
    dispatch_error = OSError("dispatch failure")
    coordinator.async_request_refresh = AsyncMock(side_effect=refresh_error)
    setter = AsyncMock(return_value=dispatch == "accepted")
    if dispatch == "raise":
        setter.side_effect = dispatch_error
    elif dispatch == "cancel":
        setter.side_effect = asyncio.CancelledError
    phoenix = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", setter)
    monkeypatch.setattr(AlexaAPI, "set_light_state", phoenix)
    expected_error = {
        "accepted": RuntimeError,
        "raise": OSError,
        "reject": HomeAssistantError,
        "cancel": asyncio.CancelledError,
    }
    with pytest.raises(expected_error[dispatch]) as caught:
        await entity.async_turn_on()
    if dispatch == "raise":
        assert caught.value is dispatch_error
    elif dispatch == "accepted":
        assert caught.value is refresh_error
    elif dispatch == "reject":
        assert "did not confirm" in str(caught.value)
    assert ("confirmation also failed" in caplog.text) == (dispatch != "accepted")
    if dispatch != "accepted":
        assert entity.entity_id in caplog.text
        assert "test-account@example.com" not in caplog.text
    assert entity.is_on is (dispatch == "accepted")
    coordinator.async_request_refresh.assert_awaited_once()
    setter.side_effect = None
    setter.return_value = True
    coordinator.async_request_refresh.side_effect = None
    await entity.async_turn_off()
    assert entity.is_on is False
    assert setter.await_count == coordinator.async_request_refresh.await_count == 2
    phoenix.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("separate", "nested", "offset", "expected"),
    [
        (None, 0.2, None, 0.2),
        (None, 0, None, 0),
        (None, 1.2, None, None),
        (20, 0.7, -1, 0.2),
        (20, 0.7, 0, 0.2),
        (20, 0.7, 1, 0.7),
        (20, 0.7, None, 0.2),
    ],
)
async def test_color_write_reuses_best_brightness_property(
    graph_ql_light, separate, nested, offset, expected
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        samples = []
        if separate is not None:
            samples.append(_light_sample("Brightness", "brightness", separate))
        if offset is not None:
            clock.tick(timedelta(seconds=offset))
        color = _light_sample(
            "Color",
            "color",
            {"hue": 0, "saturation": 1, "brightness": nested},
            timestamped=offset is not None,
        )
        light.coordinator.data = {"bulb": [*samples, color]}
        if expected is None:
            with pytest.raises(
                HomeAssistantError, match="known or explicit brightness"
            ):
                await light.async_turn_on(hs_color=(120, 100))
            setter.assert_not_awaited()
        else:
            await light.async_turn_on(hs_color=(120, 100))
            assert setter.await_args.kwargs["color"][2] == expected
        clock.tick(timedelta(seconds=2))
        await light.async_turn_on(hs_color=(120, 100), brightness=204)
        assert setter.await_args.kwargs["color"][2] == 0.8
        clock.tick(timedelta(seconds=17))
        await light.async_turn_on(hs_color=(240, 100))
        assert setter.await_args.kwargs["color"][2] == 0.8


@pytest.mark.asyncio
@pytest.mark.parametrize("phoenix", [False, True])
@pytest.mark.parametrize("power_on", [False, True])
async def test_power_write_keeps_observed_attribute_fallbacks(
    graph_ql_light, monkeypatch, phoenix, power_on
):
    light, setter = graph_ql_light
    if phoenix:
        account = light.hass.test_entry.runtime_data
        account["control_endpoint_snapshot"] = (light._login, [])
        legacy = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
        monkeypatch.setattr(AlexaAPI, "set_light_state", legacy)

    def samples(level, hue, temperature):
        return {
            "bulb": [
                _light_sample("Brightness", "brightness", level),
                _light_sample("Color", "color", {"hue": hue, "saturation": 1}),
                _light_sample(
                    "ColorTemperature", "colorTemperatureInKelvin", temperature
                ),
            ]
        }

    light.coordinator.data = samples(50, 0, 2700)
    if power_on:
        await light.async_turn_on()
    else:
        await light.async_turn_off()
    if phoenix:
        legacy.assert_awaited_once()
        setter.assert_not_awaited()
    light.coordinator.data = {}
    assert (light.brightness, light.hs_color, light.color_temp_kelvin) == (
        128,
        (0, 100),
        2700,
    )
    assert light._requested_brightness_at is light._requested_color_at is None
    assert (
        light._requested_ha_brightness
        is light._requested_hs
        is light._requested_kelvin
        is None
    )
    light.coordinator.data = samples(60, 120, 4000)
    assert (light.brightness, light.hs_color, light.color_temp_kelvin) == (
        153,
        (120, 100),
        4000,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ({"brightness": 51}, {"brightness": 204}, 204),
        (
            {"hs_color": (0, 100), "brightness": 153},
            {"hs_color": (120, 100)},
            0.6,
        ),
        ({"brightness": 204}, {"hs_color": (120, 100)}, 0.8),
    ],
)
async def test_overlapping_light_writes_serialize_dispatch(
    graph_ql_light, first, second, expected
):
    light, setter = graph_ql_light
    release_write = asyncio.Event()
    release_refresh = asyncio.Event()
    refresh_started = asyncio.Event()

    async def dispatch(*args, **kwargs):
        if setter.await_count == 1:
            await release_write.wait()
        return True

    async def refresh():
        if not refresh_started.is_set():
            refresh_started.set()
            await release_refresh.wait()
            raise RuntimeError("confirmation failed")

    setter.side_effect = dispatch
    light.coordinator.async_request_refresh.side_effect = refresh
    loop = asyncio.get_running_loop()
    first_task = asyncio.Task(light.async_turn_on(**first), loop=loop, eager_start=True)
    second_task = asyncio.Task(
        light.async_turn_on(**second), loop=loop, eager_start=True
    )
    try:
        assert setter.await_count == 1
        release_write.set()
        await asyncio.wait_for(refresh_started.wait(), timeout=5)
        await asyncio.wait_for(second_task, timeout=5)
        assert not first_task.done()
        if "brightness" in second:
            assert light.brightness == expected
        elif "brightness" in first:
            assert setter.await_args.kwargs["color"][2] == expected
            if "hs_color" in second:
                assert light.hs_color == second["hs_color"]
        else:
            assert light.hs_color == expected
        release_refresh.set()
        with pytest.raises(RuntimeError, match="confirmation failed"):
            await asyncio.wait_for(first_task, timeout=5)
    finally:
        release_write.set()
        release_refresh.set()
        await asyncio.gather(first_task, second_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reject", "raise", "cancel"])
async def test_failed_inflight_light_write_unblocks_next(graph_ql_light, failure):
    light, setter = graph_ql_light
    release = asyncio.Event()

    async def dispatch(*args, **kwargs):
        if setter.await_count > 1:
            return True
        await release.wait()
        if failure == "raise":
            raise RuntimeError("setter failed")
        return False

    setter.side_effect = dispatch
    loop = asyncio.get_running_loop()
    first = asyncio.Task(
        light.async_turn_on(brightness=51), loop=loop, eager_start=True
    )
    second = asyncio.Task(
        light.async_turn_on(brightness=204), loop=loop, eager_start=True
    )
    if failure == "cancel":
        first.cancel()
    release.set()
    error = {
        "cancel": asyncio.CancelledError,
        "raise": RuntimeError,
        "reject": HomeAssistantError,
    }
    with pytest.raises(error[failure]):
        await asyncio.wait_for(first, timeout=5)
    await asyncio.wait_for(second, timeout=5)
    assert light.brightness == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamped", [True, False])
async def test_color_command_brightness_outlives_display_ttl(
    graph_ql_light, timestamped
):
    """Keep known old readback out of writes and remember newer readback."""
    light, setter = graph_ql_light

    async def assert_color_level(level, **kwargs):
        await light.async_turn_on(hs_color=(0, 100), **kwargs)
        assert setter.await_args.kwargs["color"][2] == level

    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        stale = _light_sample("Brightness", "brightness", 20, timestamped=timestamped)
        light.coordinator.data = {"bulb": [stale]}
        clock.tick(timedelta(seconds=1))
        await light.async_turn_on(brightness=204)
        await assert_color_level(0.8)
        clock.tick(timedelta(seconds=16))
        assert light.brightness == 204
        await assert_color_level(0.8)
        await assert_color_level(0.8)
        light.coordinator.data = {}
        await assert_color_level(0.8)

        clock.tick(timedelta(seconds=1))
        newer = _light_sample("Brightness", "brightness", 60, timestamped=timestamped)
        _publish_brightness_poll(light, [newer], 2, light_module.monotonic())
        light.coordinator.data = {}
        await assert_color_level(0.6)
        light.coordinator.data = {"bulb": [stale]}
        await assert_color_level(0.6)
        await assert_color_level(0.4, brightness=102)
        assert setter.await_args.kwargs["brightness"] == 40


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamped", [True, False])
@pytest.mark.parametrize("request_hs", [True, False])
async def test_external_color_mode_supersedes_requested_mode(
    graph_ql_light, request_hs, timestamped
):
    """An external mode change survives omitted and provably older samples."""
    light, _ = graph_ql_light
    requested_mode = ColorMode.HS if request_hs else ColorMode.COLOR_TEMP
    external_mode = ColorMode.COLOR_TEMP if request_hs else ColorMode.HS

    def sample(mode, *, timestamped=True):
        if mode == ColorMode.HS:
            return _light_sample(
                "Color", "color", {"hue": 120, "saturation": 1}, timestamped=timestamped
            )
        return _light_sample(
            "ColorTemperature",
            "colorTemperatureInKelvin",
            4000,
            timestamped=timestamped,
        )

    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        stale = sample(external_mode, timestamped=timestamped)
        light.coordinator.data = {"bulb": [stale]}
        clock.tick(timedelta(seconds=1))
        if request_hs:
            await light.async_turn_on(hs_color=(0, 100), brightness=153)
        else:
            await light.async_turn_on(color_temp_kelvin=2700)
        requested_at = light._requested_color_at
        clock.tick(timedelta(seconds=1))
        assert light.color_mode == requested_mode
        light.coordinator.data = {}
        assert light.color_mode == requested_mode
        light.coordinator.data = {"bulb": [stale]}
        clock.tick(timedelta(seconds=16))
        assert light.color_mode == requested_mode

        seen = sample(requested_mode, timestamped=timestamped)
        seen_at = light_module.monotonic()
        _publish_brightness_poll(light, [seen], 1, seen_at)
        clock.tick(timedelta(seconds=1))
        external = sample(external_mode, timestamped=timestamped)
        _publish_brightness_poll(light, [external], 2, light_module.monotonic())
        assert light.coordinator.data == {"bulb": [external]}
        clock.tick(timedelta(seconds=1))
        await light.async_turn_off()
        await light.async_turn_on(brightness=102)
        assert light._requested_color_at == requested_at
        assert light.color_mode == external_mode
        light._handle_coordinator_update()
        light.coordinator.data = {}
        assert light.color_mode == external_mode
        if timestamped:
            _publish_brightness_poll(light, [seen], 1, seen_at)
            assert light.color_mode == external_mode
        _publish_brightness_poll(light, [stale], 0, seen_at - 30)
        assert light.color_mode == external_mode
        if request_hs:
            assert light.hs_color is None
            assert light.color_temp_kelvin == 4000
        else:
            assert light.hs_color == (120, 100)
            assert light.color_temp_kelvin is None


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_hs", [True, False])
async def test_single_color_mode_ignores_unsupported_sample(
    graph_ql_light, supports_hs
):
    """Readback for an unsupported capability cannot override accepted color."""
    light, _ = graph_ql_light
    mode = ColorMode.HS if supports_hs else ColorMode.COLOR_TEMP
    light._attr_supported_color_modes = [mode]
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        if supports_hs:
            await light.async_turn_on(hs_color=(0, 100), brightness=153)
        else:
            await light.async_turn_on(color_temp_kelvin=2700)
        clock.tick(timedelta(seconds=1))
        if supports_hs:
            supported = _light_sample("Color", "color", {"hue": 240, "saturation": 1})
            _publish_brightness_poll(light, [supported], 1, light_module.monotonic())
            clock.tick(timedelta(seconds=1))
            sample = _light_sample("ColorTemperature", "colorTemperatureInKelvin", 4000)
        else:
            supported = _light_sample(
                "ColorTemperature", "colorTemperatureInKelvin", 4000
            )
            _publish_brightness_poll(light, [supported], 1, light_module.monotonic())
            clock.tick(timedelta(seconds=1))
            sample = _light_sample("Color", "color", {"hue": 120, "saturation": 1})
        _publish_brightness_poll(light, [sample], 2, light_module.monotonic())
        assert light.coordinator.data == {"bulb": [supported]}
        assert light.color_mode == mode
        if supports_hs:
            assert light.hs_color == (240, 100)
        else:
            assert light.color_temp_kelvin == 4000


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_order", list(permutations((1, 2, 3))))
async def test_mixed_color_polls_converge_in_every_completion_order(
    graph_ql_light, completion_order
):
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        await light.async_turn_on(color_temp_kelvin=2700)
        clock.tick(timedelta(seconds=10))
        temperature = _light_sample(
            "ColorTemperature", "colorTemperatureInKelvin", 4000
        )
        clock.tick(timedelta(seconds=10))
        timestamped_hs = _light_sample("Color", "color", {"hue": 0, "saturation": 1})
        untimestamped_hs = _light_sample(
            "Color", "color", {"hue": 120, "saturation": 1}, timestamped=False
        )
        now = light_module.monotonic()
        polls = {1: timestamped_hs, 2: untimestamped_hs, 3: temperature}
        for sequence in completion_order:
            _publish_brightness_poll(light, [polls[sequence]], sequence, now + sequence)
        assert light.coordinator.data == {"bulb": [untimestamped_hs]}
        assert light.hs_color == (120, 100)
        assert light.color_mode == ColorMode.HS
        assert light.color_temp_kelvin is None

        clock.tick(_RETAINED_SAMPLE_TTL + timedelta(seconds=2))
        _publish_brightness_poll(light, [], 4, light_module.monotonic())
        assert light.coordinator.data == {"bulb": [temperature]}
        assert light.hs_color is None
        assert light.color_mode == ColorMode.COLOR_TEMP
        assert light.color_temp_kelvin == 4000


@pytest.mark.asyncio
async def test_switch_dispatch_order_and_newer_external_power(monkeypatch):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    switch = SmartSwitch(coordinator, login, {"id": "plug", "name": "Plug"})
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "plug"}}],
        ),
    }
    switch.hass = _hass_for_account(account)
    monkeypatch.setattr(switch, "schedule_update_ha_state", MagicMock())
    dispatch_started, release_dispatch = asyncio.Event(), asyncio.Event()
    confirm_started, release_confirm = asyncio.Event(), asyncio.Event()

    async def setter(_login, _entity_id, power_on, **kwargs):
        if power_on:
            dispatch_started.set()
            await release_dispatch.wait()
        return True

    async def confirm():
        if not confirm_started.is_set():
            assert switch.is_on is False
            confirm_started.set()
            await release_confirm.wait()

    coordinator.async_request_refresh.side_effect = confirm
    gql = AsyncMock(side_effect=setter)
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", gql)
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        async with asyncio.timeout(5):
            first = asyncio.create_task(switch.async_turn_on())
            await dispatch_started.wait()
            dispatched_at = datetime.now(timezone.utc)
            second = asyncio.Task(
                switch.async_turn_off(),
                loop=asyncio.get_running_loop(),
                eager_start=True,
            )
            try:
                assert gql.await_count == 1
                clock.tick(timedelta(seconds=1))
                coordinator.data = {
                    "plug": [_light_sample("Power", "powerState", "OFF")]
                }
                clock.tick(timedelta(seconds=1))
                release_dispatch.set()
                await confirm_started.wait()
                await second
                assert switch._requested_state_at > dispatched_at
                assert switch._requested_power is False
                assert not first.done()
            finally:
                release_dispatch.set()
                release_confirm.set()
                await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.asyncio
async def test_white_readback_preserves_temperature_mode(graph_ql_light):
    """A white HS readback retains the previous temperature for a dual-mode light."""
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        await light.async_turn_on(color_temp_kelvin=2700)
        clock.tick(timedelta(seconds=1))
        light.coordinator.data = {
            "bulb": [_light_sample("Color", "color", {"hue": 0, "saturation": 0})]
        }
        light._handle_coordinator_update()
        assert light.hs_color == (0, 0)
        assert light.color_mode == ColorMode.COLOR_TEMP
        assert light.color_temp_kelvin == 2700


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
    entity.hass = _hass_for_account(account)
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
        with pytest.raises(
            HomeAssistantError, match="confirm every|request failed|did not accept"
        ):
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


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_samples", [False, True])
@pytest.mark.parametrize("reverse_completion", [False, True])
async def test_retained_color_removes_every_unselected_instance(
    graph_ql_light, reverse_samples, reverse_completion
):
    light, _ = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        hs = _light_sample(
            "Color", "color", {"hue": 120, "saturation": 1, "brightness": 0.3}
        )
        temperature = _light_sample(
            "ColorTemperature", "colorTemperatureInKelvin", 2700
        )
        temperature2 = {**temperature, "instance": "alternate"}
        power = _light_sample("Power", "powerState", "ON")
        clock.tick(timedelta(seconds=1))
        winner = _light_sample("ColorTemperature", "colorTemperatureInKelvin", 4000)
        winner["instance"] = "selected"
        clock.tick(timedelta(seconds=1))
        first = [hs, {**hs, "instance": "alternate"}, temperature, temperature2, power]
        now = light_module.monotonic()
        polls = [
            (first[::-1] if reverse_samples else first, 1, now),
            ([winner], 2, now + 1),
        ]
        for samples, sequence, started in polls[::-1] if reverse_completion else polls:
            _publish_brightness_poll(light, samples, sequence, started)
        assert len(light.coordinator.data["bulb"]) == 2
        assert winner in light.coordinator.data["bulb"]
        assert power in light.coordinator.data["bulb"]
        assert (
            len(light.coordinator.entity_sample_observations) == 3
        )  # two samples and upstream last-read marker
        assert light.color_mode == ColorMode.COLOR_TEMP
        assert light.color_temp_kelvin == 4000
        assert light.hs_color is None
        assert light._color_brightness == 0.3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"hue": 20},
        {"saturation": 1},
        {"hue": True, "saturation": 1},
        {"hue": 20, "saturation": "1"},
        {"hue": float("nan"), "saturation": 1},
        {"hue": 20, "saturation": float("inf")},
        {"hue": 361, "saturation": 1},
        {"hue": 20, "saturation": -0.1},
    ],
)
@pytest.mark.parametrize("level", [0, 0.2])
async def test_invalid_hs_preserves_temperature_and_nested_brightness(
    graph_ql_light, invalid, level
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        await light.async_turn_on(color_temp_kelvin=2700)
        clock.tick(timedelta(seconds=1))
        temp = _light_sample("ColorTemperature", "colorTemperatureInKelvin", 4000)
        _publish_brightness_poll(light, [temp], 1, light_module.monotonic())
        clock.tick(timedelta(seconds=1))
        incomplete = _light_sample("Color", "color", {**invalid, "brightness": level})
        _publish_brightness_poll(light, [incomplete], 2, light_module.monotonic())
        assert light.coordinator.data == {"bulb": [temp]}
        assert light.color_mode == ColorMode.COLOR_TEMP
        assert light.color_temp_kelvin == 4000
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == level


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss", ["last_account", "another_account", "replace", "reset", "before"]
)
async def test_graphql_loses_account_ownership_without_acceptance(graph_ql_light, loss):
    light, setter = graph_ql_light
    account = light.hass.test_entry.runtime_data
    started = asyncio.Event()
    release = asyncio.Event()
    on_accepted = MagicMock()

    async def dispatch(*args, **kwargs):
        started.set()
        await release.wait()
        return True

    setter.side_effect = dispatch
    if loss == "before":
        light.hass.test_entry.runtime_data = None
        with pytest.raises(HomeAssistantError, match="requires the current login"):
            await async_control_gql(light, True, on_accepted=on_accepted)
        setter.assert_not_awaited()
    else:
        async with asyncio.timeout(5):
            command = asyncio.create_task(
                async_control_gql(light, True, on_accepted=on_accepted)
            )
            try:
                await started.wait()
                if loss == "replace":
                    account["login_obj"] = SimpleNamespace(email="test")
                elif loss == "reset":
                    invalidate_discovery_authentication(account)
                elif loss == "another_account":
                    light.hass.test_entry.runtime_data = None
                else:
                    light.hass.test_entry.runtime_data = None
            finally:
                release.set()
                with pytest.raises(HomeAssistantError, match="login changed"):
                    await command
        light.coordinator.async_request_refresh.assert_awaited_once()
    on_accepted.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("different_instance", [False, True])
@pytest.mark.parametrize("zero", [False, True])
async def test_graphql_poll_keeps_valid_light_candidates(
    graph_ql_light, monkeypatch, reverse, different_instance, zero
):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        level = 0 if zero else 0.2
        hs = _light_sample(
            "Color", "color", {"hue": 120, "saturation": 1, "brightness": level}
        )
        hs["instance"] = "first"
        dedicated = _light_sample("Brightness", "brightness", 60)
        clock.tick(timedelta(seconds=1))
        empty = _light_sample("Color", "color", {})
        empty["instance"] = "second" if different_instance else "first"
        invalid = _light_sample("Brightness", "brightness", 120)
        untimestamped = {**hs}
        untimestamped.pop("timeOfSample")
        samples = [hs, empty, dedicated, invalid, untimestamped]
        if reverse:
            samples.reverse()
        state = AsyncMock(return_value={"bulb": samples})
        monkeypatch.setattr(AlexaAPI, "get_entity_state_gql", state)
        endpoints = [{"id": "endpoint", "legacyAppliance": {"entityId": "bulb"}}]
        raw = await get_entity_data(
            light._login, ["bulb"], endpoints=endpoints, graphql_light_ids={"bulb"}
        )
        assert raw == {"bulb": samples}
        _publish_brightness_poll(light, raw["bulb"], 1, light_module.monotonic())
        assert hs in light.coordinator.data["bulb"]
        assert dedicated in light.coordinator.data["bulb"]
        assert len(light.coordinator.light_brightness_observations["bulb"]) == 3
        assert light.hs_color == (120, 100)
        await light.async_turn_on(hs_color=(240, 100))
        # Dedicated brightness wins the same-poll tie against untimestamped HS.
        assert setter.await_args.kwargs["color"][2] == 0.6

        light.coordinator.data.clear()
        light.coordinator.entity_sample_observations.clear()
        light.coordinator.light_brightness_observations.clear()
        light.coordinator.light_color_observations.clear()
        # Make the second poll genuinely newer than the accepted colour write.
        clock.tick(timedelta(seconds=1))
        state.return_value = {
            "bulb": [
                {**sample, "timeOfSample": datetime.now(timezone.utc).isoformat()}
                for sample in samples
                if sample not in (dedicated, untimestamped)
            ]
        }
        raw = await get_entity_data(
            light._login, ["bulb"], endpoints=endpoints, graphql_light_ids={"bulb"}
        )
        _publish_brightness_poll(light, raw["bulb"], 2, light_module.monotonic())
        await light.async_turn_on(hs_color=(0, 100))
        assert setter.await_args.kwargs["color"][2] == level


@pytest.mark.asyncio
async def test_accepted_brightness_survives_expired_confirmation(graph_ql_light):
    light, setter = graph_ql_light
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        await light.async_turn_on(brightness=204)
        clock.tick(timedelta(seconds=1))
        _publish_brightness_poll(
            light,
            [_light_sample("Brightness", "brightness", 80)],
            1,
            light_module.monotonic(),
        )
        clock.tick(_RETAINED_SAMPLE_TTL + timedelta(seconds=1))
        _publish_brightness_poll(light, [], 2, light_module.monotonic())
        await light.async_turn_on(hs_color=(120, 100))
        assert setter.await_args.kwargs["color"][2] == 0.8


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_login", "remap"])
async def test_color_and_brightness_are_owned_by_current_route(graph_ql_light, change):
    light, setter = graph_ql_light
    account = light.hass.test_entry.runtime_data
    routing = discovery_routing(account)
    rows = account["control_endpoint_snapshot"][1]
    routing.publish(account, 1, rows, {"bulb"}, {})
    _publish_brightness_poll(
        light,
        [_light_sample("Brightness", "brightness", 20)],
        1,
        light_module.monotonic(),
    )
    await light.async_turn_on(hs_color=(120, 100))
    assert setter.await_args.kwargs["color"][2] == 0.2
    if change == "new_login":
        invalidate_discovery_authentication(account)
        routing = discovery_routing(account)
    else:
        rows = [{**rows[0], "id": "new-endpoint"}]
    account["control_endpoint_snapshot"] = (light._login, rows)
    routing.publish(account, 2, rows, {"bulb"}, {})
    light.coordinator.data = {}
    light.coordinator.light_brightness_observations.clear()
    light.coordinator.entity_sample_observations.clear()
    assert light.hs_color is None
    assert light.color_temp_kelvin is None
    assert light.brightness is None
    setter.reset_mock()
    with pytest.raises(HomeAssistantError, match="known or explicit brightness"):
        await light.async_turn_on(hs_color=(120, 100))
    setter.assert_not_awaited()
    await light.async_turn_on(hs_color=(120, 100), brightness=153)
    assert setter.await_args.kwargs["color"][2] == 0.6


@pytest.mark.asyncio
async def test_partial_discovery_keeps_unresolved_control_in_recovery(graph_ql_light):
    light, setter = graph_ql_light
    account = light.hass.test_entry.runtime_data
    rows = account["control_endpoint_snapshot"][1]
    routing = discovery_routing(account)
    routing.publish(account, 1, rows, {"bulb"}, {})
    invalidate_discovery_authentication(account)
    routing = discovery_routing(account)
    unrelated = [{"id": "other", "legacyAppliance": {"entityId": "other"}}]
    account["control_endpoint_snapshot"] = (light._login, unrelated)
    routing.publish(account, 2, unrelated, set(), {})
    assert account["should_get_network"]
    assert routing.pending_endpoint_ids == {"bulb"}
    with pytest.raises(HomeAssistantError, match="discovery is unavailable"):
        await light.async_turn_off()
    setter.assert_not_awaited()
    # A second authentication failure must not forget the unresolved mapping.
    invalidate_discovery_authentication(account)
    routing = discovery_routing(account)
    assert "bulb" in routing.pending_endpoint_ids
    account["control_endpoint_snapshot"] = (light._login, rows)
    routing.publish(account, 3, rows, {"bulb"}, {})
    assert not account["should_get_network"]
    assert not routing.pending_endpoint_ids
    await light.async_turn_off()
    setter.assert_awaited_once()


def test_new_missing_controls_have_independent_discovery_retry_budgets():
    login = SimpleNamespace(email="test")
    account = {
        "login_obj": login,
        "devices": {"smart_switch": [{"id": "first"}, {"id": "second"}]},
    }
    first = {"id": "first-endpoint", "legacyAppliance": {"entityId": "first"}}
    second = {"id": "second-endpoint", "legacyAppliance": {"entityId": "second"}}
    unrelated = {"id": "other-endpoint", "legacyAppliance": {"entityId": "other"}}
    routing = discovery_routing(account)
    routing.publish(account, 1, [first, second, unrelated], set(), {})
    for sequence in range(2, 5):
        routing.publish(account, sequence, [second, unrelated], set(), {})
    assert not account["should_get_network"]
    assert routing.pending_endpoint_ids == {"first"}
    routing.publish(account, 5, [unrelated], set(), {})
    assert account["should_get_network"]
    assert routing.pending_endpoint_ids == {"first", "second"}
    for sequence in (6, 7):
        routing.publish(account, sequence, [unrelated], set(), {})
    assert not account["should_get_network"]
    routing.publish(account, 8, [first, unrelated], set(), {})
    assert not account["should_get_network"]
    assert routing.pending_endpoint_ids == {"second"}


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
async def test_refusal_preserved_when_legacy_refresh_raises(monkeypatch, cls, caplog):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(
        async_request_refresh=AsyncMock(side_effect=NotImplementedError)
    )
    details = {
        "id": "device",
        "name": "Device",
        "brightness": False,
        "color": False,
        "color_temperature": False,
    }
    entity = cls(coordinator, login, details)
    entity.hass = _hass_for_account({"login_obj": login})
    entity.entity_id = "switch.test_device"
    monkeypatch.setattr(
        AlexaAPI,
        "set_light_state",
        AsyncMock(return_value={"controlResponses": [{"code": "FAILED"}]}),
    )
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await entity.async_turn_off()
    coordinator.async_request_refresh.assert_awaited_once()
    assert "switch.test_device" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
@pytest.mark.parametrize("timestamped", [True, False])
@pytest.mark.parametrize("read_before_poll", [True, False])
async def test_replacement_endpoint_does_not_inherit_accepted_power(
    monkeypatch, cls, timestamped, read_before_poll
):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    entity = cls(
        coordinator,
        login,
        {
            "id": "device",
            "name": "Device",
            "brightness": False,
            "color": False,
            "color_temperature": False,
        },
    )
    rows = [{"id": "old", "legacyAppliance": {"entityId": "device"}}]
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, rows),
        "coordinator": coordinator,
    }
    entity.hass = _hass_for_account(account)
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", AsyncMock(return_value=True))
    monkeypatch.setattr(entity, "schedule_update_ha_state", MagicMock())
    routing = discovery_routing(account)
    routing.publish(account, 1, rows, {"device"} if cls is AlexaLight else set(), {})
    await entity.async_turn_on()
    assert entity.is_on is True

    coordinator.data = {
        "device": [_light_sample("Power", "powerState", "ON", timestamped=timestamped)],
        "sensor": [{"name": "temperature", "value": 21}],
    }
    replacement = [{**rows[0], "id": "replacement"}]
    account["control_endpoint_snapshot"] = (login, replacement)
    routing.publish(
        account, 2, replacement, {"device"} if cls is AlexaLight else set(), {}
    )
    assert coordinator.data == {"sensor": [{"name": "temperature", "value": 21}]}
    coordinator.data["device"] = [
        {
            "namespace": "Alexa.EndpointHealth",
            "name": "connectivity",
            "value": "OK",
        }
    ]
    assert entity.available
    if read_before_poll:
        assert entity.is_on is None
        if cls is SmartSwitch:
            assert entity.assumed_state
    # The replacement can report a valid value before the entity first reads
    # the route, with an old device-side timestamp or no timestamp at all.
    fresh = _light_sample("Power", "powerState", "OFF", timestamped=timestamped)
    if timestamped:
        fresh["timeOfSample"] = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        ).isoformat()
    coordinator.data["device"].append(fresh)
    assert entity.is_on is False
    assert entity._requested_power is None
    assert entity._requested_state_at is None
    if cls is SmartSwitch:
        assert not entity.assumed_state


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
async def test_ordinary_rediscovery_keeps_missing_control_pending(monkeypatch, cls):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(
        data={"other": [_light_sample("Power", "powerState", "ON")]},
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )
    entity = cls(
        coordinator,
        login,
        {
            "id": "device",
            "name": "Device",
            "brightness": False,
            "color": False,
            "color_temperature": False,
        },
    )
    kind = "light" if cls is AlexaLight else "smart_switch"
    light_ids = {"device"} if cls is AlexaLight else set()
    rows = [{"id": "mapped", "legacyAppliance": {"entityId": "device"}}]
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, rows),
        "devices": {kind: [{"id": "device"}]},
    }
    entity.hass = _hass_for_account(account)
    entity.schedule_update_ha_state = MagicMock()
    gql = AsyncMock(return_value=True)
    phoenix = AsyncMock(return_value={})
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", gql)
    monkeypatch.setattr(AlexaAPI, "set_light_state", phoenix)
    routing = discovery_routing(account)
    routing.publish(account, 1, rows, light_ids, {})
    assert entity.available
    # Ordinary rediscovery replaces the appliance inventory before publication.
    account["should_get_network"] = True
    account["devices"][kind] = [{"id": "never-mapped"}]
    unrelated = [{"id": "elsewhere", "legacyAppliance": {"entityId": "other"}}]
    account["control_endpoint_snapshot"] = (login, unrelated)
    routing.publish(account, 2, unrelated, set(), {})
    assert account["should_get_network"]
    assert routing.pending_endpoint_ids == {"device"}
    assert not entity.available
    with pytest.raises(HomeAssistantError, match="discovery is unavailable"):
        await entity.async_turn_off()
    phoenix.assert_not_awaited()
    gql.assert_not_awaited()
    # Repeated successful snapshots exhaust the retry budget without allowing
    # a previously mapped control to fall back to Phoenix.
    for sequence in range(3, 7):
        routing.publish(account, sequence, unrelated, set(), {})
        assert account["should_get_network"] is (sequence == 3)
        assert routing.pending_endpoint_ids == {"device"}
        assert not entity.available
        with pytest.raises(HomeAssistantError, match="discovery is unavailable"):
            await entity.async_turn_off()
    phoenix.assert_not_awaited()
    gql.assert_not_awaited()
    # A control which was never mapped can still use Phoenix.
    other = cls(
        coordinator,
        login,
        {
            "id": "never-mapped",
            "name": "Other",
            "brightness": False,
            "color": False,
            "color_temperature": False,
        },
    )
    other.hass = entity.hass
    other.schedule_update_ha_state = MagicMock()
    assert other.available
    await other.async_turn_off()
    phoenix.assert_awaited_once()
    account["devices"][kind] = [{"id": "device"}]
    account["control_endpoint_snapshot"] = (login, rows)
    routing.publish(account, 7, rows, light_ids, {})
    assert not account["should_get_network"]
    assert not routing.pending_endpoint_ids
    assert not routing.missing_control_discoveries
    assert entity.available
    await entity.async_turn_off()
    gql.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
@pytest.mark.parametrize("timestamped", [True, False])
async def test_authentication_change_retires_old_control_samples(
    monkeypatch, cls, timestamped
):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    entity = cls(
        coordinator,
        login,
        {
            "id": "device",
            "name": "Device",
            "brightness": False,
            "color": False,
            "color_temperature": False,
        },
    )
    rows = [{"id": "mapped", "legacyAppliance": {"entityId": "device"}}]
    kind = "light" if cls is AlexaLight else "smart_switch"
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (login, rows),
        "devices": {kind: [{"id": "device"}]},
        "coordinator": coordinator,
    }
    entity.hass = _hass_for_account(account)
    entity.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", AsyncMock(return_value=True))
    routing = discovery_routing(account)
    routing.publish(account, 1, rows, {"device"} if cls is AlexaLight else set(), {})
    coordinator.data = {
        "device": [_light_sample("Power", "powerState", "ON", timestamped=timestamped)],
        "sensor": [{"name": "temperature", "value": 21}],
    }
    await entity.async_turn_off()
    assert entity.is_on is False
    coordinator.light_brightness_observations = {"device": {"retained": None}}
    coordinator.light_color_observations = {"device": {"retained": None}}
    coordinator.entity_sample_observations = {
        ("device", "power"): 1,
        ("sensor", "temperature"): 2,
    }
    invalidate_discovery_authentication(account)
    coordinator.async_update_listeners.assert_called_once()
    # Old refreshes can return coordinator.data while authentication recovers.
    assert entity.is_on is None
    assert "device" not in coordinator.data
    assert "sensor" in coordinator.data
    assert coordinator.light_brightness_observations == {}
    assert coordinator.light_color_observations == {}
    assert coordinator.entity_sample_observations == {("sensor", "temperature"): 2}
    if cls is SmartSwitch:
        assert entity.assumed_state
    account["control_endpoint_snapshot"] = (login, rows)
    routing.publish(account, 2, rows, {"device"} if cls is AlexaLight else set(), {})
    coordinator.data["device"] = [
        _light_sample("Power", "powerState", "ON", timestamped=False)
    ]
    assert entity.is_on is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [AlexaLight, SmartSwitch])
async def test_late_phoenix_ack_cannot_update_new_graphql_owner(monkeypatch, cls):
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    entity = cls(
        coordinator,
        login,
        {
            "id": "device",
            "name": "Device",
            "brightness": True,
            "color": False,
            "color_temperature": False,
        },
    )
    account = {"login_obj": login, "control_endpoint_snapshot": (login, [])}
    entity.hass = _hass_for_account(account)
    entity.schedule_update_ha_state = MagicMock()
    started, release = asyncio.Event(), asyncio.Event()

    async def phoenix(*args, **kwargs):
        started.set()
        await release.wait()
        return {"controlResponses": [{"code": "SUCCESS"}]}

    monkeypatch.setattr(AlexaAPI, "set_light_state", phoenix)
    gql = AsyncMock(return_value=True)
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", gql)
    routing = discovery_routing(account)
    routing.publish(account, 1, [], set(), {})
    task = asyncio.create_task(entity.async_turn_on())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        rows = [{"id": "replacement", "legacyAppliance": {"entityId": "device"}}]
        account["control_endpoint_snapshot"] = (login, rows)
        routing.publish(
            account, 2, rows, {"device"} if cls is AlexaLight else set(), {}
        )
        assert entity.is_on is None
        release.set()
        with pytest.raises(HomeAssistantError, match="changed during"):
            await task
        assert entity.is_on is None
        entity.schedule_update_ha_state.assert_not_called()
        coordinator.async_request_refresh.assert_awaited_once()
        gql.assert_not_awaited()
        await entity.async_turn_off()
        gql.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamped", [True, False])
async def test_switch_power_retention_after_request_window(monkeypatch, timestamped):
    """An expired optimistic window does not refresh a retained dated sample."""
    login = SimpleNamespace(email="test")
    coordinator = MagicMock(data={}, async_request_refresh=AsyncMock())
    switch = SmartSwitch(coordinator, login, {"id": "plug", "name": "Plug"})
    account = {
        "login_obj": login,
        "control_endpoint_snapshot": (
            login,
            [{"id": "endpoint", "legacyAppliance": {"entityId": "plug"}}],
        ),
    }
    switch.hass = _hass_for_account(account)
    switch.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(AlexaAPI, "set_light_state_gql", AsyncMock(return_value=True))

    def publish(sequence, states, started):
        coordinator.data, coordinator.entity_sample_observations = (
            retain_entity_samples(
                {"plug"},
                coordinator.data,
                coordinator.entity_sample_observations,
                {"plug": states},
                poll_sequence=sequence,
                now=started,
                ttl=_RETAINED_SAMPLE_TTL,
            )
        )

    coordinator.entity_sample_observations = {}
    with freeze_time("2026-12-04T12:00:00Z", real_asyncio=True) as clock:
        stale = _light_sample("Power", "powerState", "OFF", timestamped=timestamped)
        publish(1, [stale], light_module.monotonic())
        assert switch.is_on is False
        clock.tick(timedelta(seconds=1))
        await switch.async_turn_on()
        assert switch.is_on is True
        clock.tick(timedelta(seconds=16))
        publish(2, [], light_module.monotonic())
        assert switch.is_on is timestamped
        assert switch.assumed_state is timestamped
        # A later power-bearing poll may legitimately still report OFF, even
        # with an unchanged device timestamp.
        publish(3, [stale], light_module.monotonic())
        assert switch.is_on is False
        assert not switch.assumed_state
        newer = _light_sample("Power", "powerState", "ON", timestamped=timestamped)
        publish(4, [newer], light_module.monotonic())
        assert switch.is_on is True
