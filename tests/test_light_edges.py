"""Edge-case coverage tests for the Alexa Media light platform."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import hide_email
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


async def test_light_setup_entry_marks_forwarded_and_propagates_failure():
    """Successful platform setup marks forwarding; failure does not."""
    hass = MagicMock()
    entry = SimpleNamespace(data={"email": EMAIL}, options={})
    account = {}
    with (
        patch.object(
            light_platform, "async_setup_platform", AsyncMock(return_value=True)
        ),
        patch.object(
            light_platform,
            "get_account_for_entry_or_email",
            return_value=account,
        ),
    ):
        assert await light_platform.async_setup_entry(hass, entry, MagicMock())
    assert account["account_light_forwarded"] is True
    assert "light_add_devices" in account

    failed_account = {}
    with (
        patch.object(
            light_platform, "async_setup_platform", AsyncMock(return_value=False)
        ),
        patch.object(
            light_platform,
            "get_account_for_entry_or_email",
            return_value=failed_account,
        ),
    ):
        assert await light_platform.async_setup_entry(hass, entry, MagicMock()) is False
    assert "account_light_forwarded" not in failed_account


async def test_light_refresh_adds_only_new_inventory_entities():
    """A refresh adds newly discovered lights without duplicating existing ones."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account([_details(id="light-1", is_hue_v1=False)])
    callback = MagicMock()
    with (
        patch("custom_components.alexa_media.light.get_account", return_value=account),
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        assert await light_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )
        account["devices"]["light"].append(_details(id="light-2", is_hue_v1=False))
        assert await light_platform.async_setup_platform(
            hass, {"email": EMAIL}, callback
        )

    assert [light.alexa_entity_id for light in account["entities"]["light"]] == [
        "light-1",
        "light-2",
    ]
    assert [light.alexa_entity_id for light in add_devices.call_args.args[1]] == [
        "light-2"
    ]


async def test_light_refresh_helper_cleans_config_and_handles_failures(caplog):
    """The refresh helper skips missing adders, strips passwords, and logs errors."""
    hass = MagicMock()
    assert await light_platform.async_refresh_lights(hass, {"email": EMAIL}, {}) is (
        False
    )

    account = {"light_add_devices": MagicMock()}
    config = {
        "email": EMAIL,
        "password": "secret",  # noqa: S105  # nosec B105
        "otp_secret": "OTP",  # noqa: S105  # nosec B105
        "oauth": {"access_token": "token"},  # noqa: S105  # nosec B105
        "url": "amazon.com",
    }
    with patch.object(
        light_platform, "async_setup_platform", AsyncMock(return_value=True)
    ) as setup:
        assert await light_platform.async_refresh_lights(hass, config, account) is True
    passed = setup.await_args.args[1]
    assert passed["email"] == EMAIL
    assert not ({"password", "otp_secret", "oauth"} & set(passed))
    assert config["password"] == "secret"

    with (
        patch.object(
            light_platform,
            "async_setup_platform",
            AsyncMock(side_effect=RuntimeError("refresh failed")),
        ),
        caplog.at_level(logging.ERROR, logger=light_platform.__name__),
    ):
        assert await light_platform.async_refresh_lights(hass, config, account) is (
            False
        )
    assert "Unable to refresh forwarded lights" in caplog.text
    assert hide_email(EMAIL) in caplog.text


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
                "include_devices": ["Desk Lamp"],
                "exclude_devices": ["Hue Lamp"],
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
        light_platform.hide_email(EMAIL),
        devices,
        callback,
        ["Desk Lamp"],
        ["Hue Lamp"],
    )


async def test_light_refresh_respects_filters_and_rechecks_renamed_inventory():
    """A filtered light is not cached and is added after a matching rename."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    account = _account([_details(id="light-1", name="Back Door", is_hue_v1=False)])
    callback = MagicMock()
    with (
        patch("custom_components.alexa_media.light.get_account", return_value=account),
        patch(
            "custom_components.alexa_media.light.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        assert await light_platform.async_setup_platform(
            hass,
            {"email": EMAIL, "include_devices": ["Front Door"]},
            callback,
        )
        assert account["entities"]["light"] == []
        assert add_devices.await_args.args[1] == []

        account["devices"]["light"][0]["name"] = "Front Door"
        assert await light_platform.async_setup_platform(
            hass,
            {"email": EMAIL, "include_devices": ["Front Door"]},
            callback,
        )

    assert [light.alexa_entity_id for light in account["entities"]["light"]] == [
        "light-1"
    ]
    assert [light.alexa_entity_id for light in add_devices.await_args.args[1]] == [
        "light-1"
    ]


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
    assert account["entities"]["light"] == []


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
