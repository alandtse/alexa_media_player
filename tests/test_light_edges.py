"""Edge-case coverage tests for the Alexa Media light platform."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
)
from homeassistant.exceptions import ConfigEntryNotReady
import pytest

from custom_components.alexa_media import light as light_platform
from custom_components.alexa_media.const import (
    CONF_EXTENDED_ENTITY_DISCOVERY,
    DOMAIN as ALEXA_DOMAIN,
)
from custom_components.alexa_media.light import (
    AlexaLight,
    alexa_brightness_to_ha,
    alexa_color_name_to_rgb,
    color_modes,
    ha_brightness_to_alexa,
    hs_to_alexa_color,
    hsb_to_alexa_color,
    kelvin_to_alexa,
    red_mean,
    rgb_to_alexa_color,
)

EMAIL = "test@example.com"


def _coordinator(data=None):
    coordinator = MagicMock()
    coordinator.data = {} if data is None else data
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


def _details(**overrides):
    details = {
        "id": "light-1",
        "name": "Desk Lamp",
        "brightness": True,
        "color": False,
        "color_temperature": False,
    }
    details.update(overrides)
    return details


def _account(devices, options=None):
    return {
        "coordinator": _coordinator(),
        "login_obj": MagicMock(),
        "options": (
            {
                CONF_EXTENDED_ENTITY_DISCOVERY: True,
            }
            if options is None
            else options
        ),
        "entities": {"light": []},
        "devices": {"light": devices},
    }


async def test_light_setup_platform_requires_account():
    with pytest.raises(ConfigEntryNotReady):
        await light_platform.async_setup_platform(MagicMock(), {}, MagicMock())


async def test_light_setup_platform_config_filters_emulated_hue():
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": {"emulated_hue"}}
    account = _account(
        [
            {
                "id": "light-1",
                "name": "Desk Lamp",
                "is_hue_v1": False,
                "brightness": True,
                "color": True,
                "color_temperature": False,
            },
            {
                "id": "light-2",
                "name": "Hue Lamp",
                "is_hue_v1": True,
                "brightness": True,
                "color": False,
                "color_temperature": False,
            },
        ]
    )

    callback = MagicMock()
    with (
        patch(
            "custom_components.alexa_media.light.get_account", return_value=account
        ) as get_account,
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        result = await light_platform.async_setup_platform(
            hass,
            {
                "email": EMAIL,
                "url": "https://alexa.amazon.com",
                "include_devices": ["Desk"],
                "exclude_devices": ["Hue"],
            },
            callback,
        )

    assert result is True
    get_account.assert_called_once_with(hass, EMAIL, "https://alexa.amazon.com")
    devices = add_devices.call_args.args[1]
    assert len(devices) == 1
    assert isinstance(devices[0], AlexaLight)
    assert devices[0].alexa_entity_id == "light-1"
    assert account["entities"]["light"] == devices
    add_devices.assert_awaited_once_with(
        light_platform.hide_email(EMAIL), devices, callback, ["Desk"], ["Hue"]
    )


async def test_light_setup_platform_discovery_info_includes_hue_without_emulated_hue():
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account(
        [
            {
                "id": "light-2",
                "name": "Hue Lamp",
                "is_hue_v1": True,
                "brightness": True,
                "color": False,
                "color_temperature": False,
            }
        ]
    )

    with (
        patch(
            "custom_components.alexa_media.light.get_account", return_value=account
        ) as get_account,
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        result = await light_platform.async_setup_platform(
            hass,
            {},
            MagicMock(),
            discovery_info={
                "config": {"email": EMAIL, "url": "https://alexa.amazon.co.uk"}
            },
        )

    assert result is True
    get_account.assert_called_once_with(hass, EMAIL, "https://alexa.amazon.co.uk")
    devices = add_devices.call_args.args[1]
    assert [light.alexa_entity_id for light in devices] == ["light-2"]


async def test_light_setup_platform_skips_when_extended_discovery_disabled():
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account(
        [
            {
                "id": "light-1",
                "name": "Desk Lamp",
                "is_hue_v1": False,
                "brightness": True,
                "color": False,
                "color_temperature": False,
            }
        ],
        options={CONF_EXTENDED_ENTITY_DISCOVERY: False},
    )
    with (
        patch(
            "custom_components.alexa_media.light.get_account", return_value=account
        ) as get_account,
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        result = await light_platform.async_setup_platform(
            hass,
            {"email": EMAIL},
            MagicMock(),
            discovery_info={"config": {"url": "https://alexa.amazon.com"}},
        )

    assert result is True
    get_account.assert_called_once_with(hass, EMAIL, "https://alexa.amazon.com")
    assert add_devices.call_args.args[1] == []
    assert account["entities"]["light"] == []


async def test_light_unload_entry_removes_all_lights():
    light_one = MagicMock(async_remove=AsyncMock())
    light_two = MagicMock(async_remove=AsyncMock())
    account = {"entities": {"light": [light_one, light_two]}}
    entry = MagicMock()
    hass = MagicMock()
    with patch(
        "custom_components.alexa_media.light.get_account_for_entry_or_email",
        return_value=account,
    ) as get_account:
        assert await light_platform.async_unload_entry(hass, entry) is True

    get_account.assert_called_once_with(hass, entry)
    light_one.async_remove.assert_awaited_once()
    light_two.async_remove.assert_awaited_once()


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        (
            {"color": True, "color_temperature": True, "brightness": True},
            [ColorMode.HS, ColorMode.COLOR_TEMP],
        ),
        (
            {"color": True, "color_temperature": False, "brightness": True},
            [ColorMode.HS],
        ),
        (
            {"color": False, "color_temperature": True, "brightness": True},
            [ColorMode.COLOR_TEMP],
        ),
        (
            {"color": False, "color_temperature": False, "brightness": True},
            [ColorMode.BRIGHTNESS],
        ),
        (
            {"color": False, "color_temperature": False, "brightness": False},
            [ColorMode.ONOFF],
        ),
    ],
)
def test_color_modes(details, expected):
    assert color_modes(details) == expected


def test_light_basic_identity_properties():
    light = AlexaLight(_coordinator(), MagicMock(), _details())
    assert light.device_name == "Desk Lamp"
    assert light.unique_id == "light-1"
    assert light.device_info == {
        "identifiers": {(ALEXA_DOMAIN, "light-1")},
        "name": "Desk Lamp",
    }


def test_color_mode_uses_white_color_temp_and_colored_hs(monkeypatch):
    light = AlexaLight(
        _coordinator(),
        MagicMock(),
        _details(color=True, color_temperature=True, brightness=True),
    )

    monkeypatch.setattr(
        light_platform, "parse_color_from_coordinator", lambda *args: None
    )
    assert light.color_mode == ColorMode.COLOR_TEMP

    monkeypatch.setattr(
        light_platform, "parse_color_from_coordinator", lambda *args: (0, 0, 1)
    )
    assert light.color_mode == ColorMode.COLOR_TEMP

    monkeypatch.setattr(
        light_platform, "parse_color_from_coordinator", lambda *args: (120, 100, 1)
    )
    assert light.color_mode == ColorMode.HS

    single = AlexaLight(
        _coordinator(),
        MagicMock(),
        _details(color=False, color_temperature=False, brightness=True),
    )
    assert single.color_mode == ColorMode.BRIGHTNESS


def test_light_coordinator_properties_and_requested_fallbacks(monkeypatch):
    light = AlexaLight(
        _coordinator(),
        MagicMock(),
        _details(color=True, color_temperature=True, brightness=True),
    )
    monkeypatch.setattr(
        light_platform, "parse_power_from_coordinator", lambda *args: None
    )
    monkeypatch.setattr(
        light_platform, "parse_brightness_from_coordinator", lambda *args: None
    )
    monkeypatch.setattr(
        light_platform,
        "parse_color_temp_from_coordinator",
        lambda *args: None,
    )
    monkeypatch.setattr(
        light_platform, "parse_color_from_coordinator", lambda *args: None
    )

    assert light.is_on is False
    assert light.brightness is None
    assert light.color_temp_kelvin is None
    assert light.hs_color is None

    light._requested_power = True
    light._requested_ha_brightness = 99
    light._requested_kelvin = 4000
    light._requested_hs = (10.0, 20.0)
    assert light.is_on is True
    assert light.brightness == 99
    assert light.color_temp_kelvin == 4000
    assert light.hs_color == (10.0, 20.0)

    monkeypatch.setattr(
        light_platform, "parse_power_from_coordinator", lambda *args: "ON"
    )
    monkeypatch.setattr(
        light_platform, "parse_brightness_from_coordinator", lambda *args: 50
    )
    monkeypatch.setattr(
        light_platform,
        "parse_color_temp_from_coordinator",
        lambda *args: 3000,
    )
    monkeypatch.setattr(
        light_platform,
        "parse_color_from_coordinator",
        lambda *args: (0, 0, 1),
    )
    assert light.is_on is True
    assert light.brightness == 127.5
    assert light.color_temp_kelvin == 2700
    assert light.hs_color == (0.0, 0.0)

    monkeypatch.setattr(
        light_platform, "parse_power_from_coordinator", lambda *args: "OFF"
    )
    assert light.is_on is False


def test_light_assumed_state_tracks_coordinator_data():
    coordinator = _coordinator({"light-1": []})
    light = AlexaLight(coordinator, MagicMock(), _details())
    assert light.assumed_state is False
    coordinator.data = {"light-2": []}
    assert light.assumed_state is True
    coordinator.data = {}
    assert light.assumed_state is True
    coordinator.data = None
    assert light.assumed_state is True


async def test_light_turn_on_with_kelvin(monkeypatch):
    light = AlexaLight(
        _coordinator(),
        MagicMock(),
        _details(color=True, color_temperature=True, brightness=True),
    )
    light.hass = MagicMock()
    light.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(light_platform, "get_account_or_none", lambda *args: None)
    set_state = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
    monkeypatch.setattr(light_platform.AlexaAPI, "set_light_state", set_state)

    light._requested_hs = (120.0, 100.0)
    await light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})

    set_state.assert_awaited_once_with(
        light._login,
        "light-1",
        True,
        brightness=None,
        color_temperature_name="soft_white",
        color_name=None,
    )
    assert light._requested_power is True
    assert light._requested_kelvin == 2700
    assert light._requested_hs is None
    assert light.color_temp_kelvin == 2700
    light.schedule_update_ha_state.assert_called_once()


async def test_light_turn_on_with_hs_color_and_brightness(monkeypatch):
    light = AlexaLight(
        _coordinator(),
        MagicMock(),
        _details(color=True, color_temperature=True, brightness=True),
    )
    light.hass = MagicMock()
    light.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(light_platform, "get_account_or_none", lambda *args: None)
    set_state = AsyncMock(return_value={"controlResponses": [{"code": "SUCCESS"}]})
    monkeypatch.setattr(light_platform.AlexaAPI, "set_light_state", set_state)

    await light.async_turn_on(**{ATTR_HS_COLOR: (120, 100), ATTR_BRIGHTNESS: 153})

    set_state.assert_awaited_once_with(
        light._login,
        "light-1",
        True,
        brightness=60.0,
        color_temperature_name=None,
        color_name="lime",
    )
    assert light._requested_power is True
    assert light._requested_ha_brightness == 153
    assert light._requested_hs == (120.0, 100.0)
    light.schedule_update_ha_state.assert_called_once()


@pytest.mark.parametrize(
    ("kelvin", "expected"),
    [
        (None, (None, None)),
        (0, (2200, "warm_white")),
        (2200, (2200, "warm_white")),
        (2400, (2200, "warm_white")),
        (2401, (2700, "soft_white")),
        (3200, (2700, "soft_white")),
        (3201, (4000, "white")),
        (4400, (4000, "white")),
        (4401, (5400, "daylight_white")),
        (6000, (5400, "daylight_white")),
        (6001, (6500, "cool_white")),
        (9000, (6500, "cool_white")),
    ],
)
def test_kelvin_to_alexa_boundaries(kelvin, expected):
    assert kelvin_to_alexa(kelvin) == expected


def test_brightness_conversions():
    assert ha_brightness_to_alexa(None) is None
    assert ha_brightness_to_alexa(255) == 100
    assert alexa_brightness_to_ha(None) is None
    assert alexa_brightness_to_ha(50) == 127.5


def test_color_helpers():
    assert red_mean((255, 0, 0), (255, 0, 0)) == 0
    assert red_mean((255, 0, 0), (255, 255, 0)) == 510.0

    assert tuple(alexa_color_name_to_rgb("dark_blue")) == (0, 0, 139)
    assert rgb_to_alexa_color((255, 0, 0)) == ((0.0, 100.0), "red")

    assert hs_to_alexa_color(None) == (None, None)
    assert hs_to_alexa_color((120, 100)) == ((120.0, 100.0), "lime")

    assert hsb_to_alexa_color(None) == (None, None)
    assert hsb_to_alexa_color((0, 0, 1)) == ((0.0, 0.0), "white")


def test_light_available_follows_coordinator():
    """AlexaLight.available reflects coordinator health and entity connectivity."""
    coordinator = _coordinator()
    coordinator.last_update_success = True
    light = AlexaLight(coordinator, MagicMock(), _details())

    coordinator.data = {
        "light-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    assert light.available is True

    coordinator.data = {
        "light-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "UNREACHABLE"},
            }
        ]
    }
    assert light.available is False

    coordinator.data = {
        "light-1": [
            {
                "namespace": "__alexa_media_polling_error__",
                "error": "DEVICE_OFFLINE",
            }
        ]
    }
    assert light.available is False

    coordinator.data = {"light-1": []}
    assert light.available is False

    coordinator.data = {"other": []}
    assert light.available is True

    coordinator.data = {
        "light-1": [
            {
                "namespace": "Alexa.EndpointHealth",
                "name": "connectivity",
                "value": {"value": "OK"},
            }
        ]
    }
    coordinator.last_update_success = False
    assert light.available is False


async def test_light_setup_skips_existing_entities_and_marks_ready():
    """Refreshing lights does not duplicate existing entities and clears pending."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account(
        [
            {
                "id": "light-1",
                "name": "Desk Lamp",
                "is_hue_v1": False,
                "brightness": True,
                "color": False,
                "color_temperature": False,
            }
        ]
    )
    account["entities"]["light"] = [MagicMock(alexa_entity_id="light-1")]
    account["dependent_platform_refresh_pending"] = {"light"}

    with (
        patch("custom_components.alexa_media.light.get_account", return_value=account),
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        assert await light_platform.async_setup_platform(
            hass, {"email": EMAIL}, MagicMock()
        )

    assert add_devices.call_args.args[1] == []
    assert account["dependent_platform_refresh_pending"] == set()


async def test_light_rejected_add_keeps_storage_empty_for_retry():
    """A rejected add does not record lights or clear the pending marker."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account(
        [
            {
                "id": "light-1",
                "name": "Desk Lamp",
                "is_hue_v1": False,
                "brightness": True,
                "color": False,
                "color_temperature": False,
            }
        ]
    )
    account["dependent_platform_refresh_pending"] = {"light"}

    with (
        patch("custom_components.alexa_media.light.get_account", return_value=account),
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(side_effect=[False, True]),
        ) as add_devices,
    ):
        assert (
            await light_platform.async_setup_platform(
                hass, {"email": EMAIL}, MagicMock()
            )
            is False
        )
        assert account["entities"]["light"] == []
        assert account["dependent_platform_refresh_pending"] == {"light"}
        assert (
            await light_platform.async_setup_platform(
                hass, {"email": EMAIL}, MagicMock()
            )
            is True
        )

    assert len(account["entities"]["light"]) == 1
    assert account["dependent_platform_refresh_pending"] == set()
    assert add_devices.await_count == 2
