"""Tests for Echo-connected light and switch control responses."""

from unittest.mock import AsyncMock, MagicMock

from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.alexa_media import (
    light as light_platform,
    switch as switch_platform,
)
from custom_components.alexa_media.light import AlexaLight
from custom_components.alexa_media.switch import SmartSwitch

REFUSED_RESPONSES = [
    pytest.param(None, id="no-response"),
    pytest.param("Forbidden", id="non-dict"),
    pytest.param(
        {"controlResponses": [{"code": "SUCCESS"}, {"code": "TARGET_UNREACHABLE"}]},
        id="non-success-entry",
    ),
    pytest.param({"controlResponses": [{}]}, id="entry-without-code"),
    pytest.param({"controlResponses": "ERROR"}, id="non-list"),
    pytest.param({"controlResponses": [None]}, id="non-dict-entry"),
]

ACCEPTED_RESPONSES = [
    pytest.param({"controlResponses": [{"code": "SUCCESS"}]}, id="success"),
    pytest.param({"controlResponses": []}, id="empty"),
    pytest.param({}, id="missing"),
    pytest.param({"controlResponses": None}, id="null"),
]


def _coordinator():
    coordinator = MagicMock()
    coordinator.data = {}
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


def _light(monkeypatch):
    light = AlexaLight(
        _coordinator(),
        MagicMock(),
        {
            "id": "light-1",
            "name": "Desk Lamp",
            "brightness": True,
            "color": False,
            "color_temperature": False,
        },
    )
    light.hass = MagicMock()
    light.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(light_platform, "get_account_or_none", lambda *_: None)
    return light


def _switch(monkeypatch):
    switch = SmartSwitch(
        _coordinator(), MagicMock(), {"id": "switch-1", "name": "Coffee Maker"}
    )
    switch.hass = MagicMock()
    switch.schedule_update_ha_state = MagicMock()
    monkeypatch.setattr(switch_platform, "get_account_or_none", lambda *_: None)
    return switch


def _patch_set_light_state(monkeypatch, module, response):
    monkeypatch.setattr(module.AlexaAPI, "set_light_state_gql", None)
    set_light_state = AsyncMock(return_value=response)
    monkeypatch.setattr(module.AlexaAPI, "set_light_state", set_light_state)
    return set_light_state


@pytest.mark.parametrize("response", REFUSED_RESPONSES)
async def test_light_refused_control_refreshes_and_raises(monkeypatch, response):
    """A refused light command requests a refresh and fails the service call."""
    _patch_set_light_state(monkeypatch, light_platform, response)
    light = _light(monkeypatch)

    with pytest.raises(HomeAssistantError, match="Desk Lamp"):
        await light.async_turn_on(brightness=128)

    light.coordinator.async_request_refresh.assert_awaited_once()
    light.schedule_update_ha_state.assert_not_called()
    assert light._requested_power is None
    assert light._requested_state_at is None
    assert light.is_on is False


@pytest.mark.parametrize("response", ACCEPTED_RESPONSES)
async def test_light_accepted_control_keeps_requested_state(monkeypatch, response):
    """An accepted light command records the requested state without a refresh."""
    set_light_state = _patch_set_light_state(monkeypatch, light_platform, response)
    light = _light(monkeypatch)

    await light.async_turn_on(brightness=128)

    set_light_state.assert_awaited_once_with(
        light._login,
        "light-1",
        True,
        brightness=light_platform.ha_brightness_to_alexa(128),
        color_temperature_name=None,
        color_name=None,
    )
    light.coordinator.async_request_refresh.assert_not_awaited()
    light.schedule_update_ha_state.assert_called_once()
    assert light._requested_power is True
    assert light._requested_ha_brightness == 128
    assert light._requested_state_at is not None
    assert light.is_on is True
    assert light.brightness == 128


@pytest.mark.parametrize("response", REFUSED_RESPONSES)
async def test_switch_refused_control_refreshes_and_raises(monkeypatch, response):
    """A refused switch command requests a refresh and fails the service call."""
    _patch_set_light_state(monkeypatch, switch_platform, response)
    switch = _switch(monkeypatch)

    with pytest.raises(HomeAssistantError, match="Coffee Maker"):
        await switch.async_turn_on()

    switch.coordinator.async_request_refresh.assert_awaited_once()
    switch.schedule_update_ha_state.assert_not_called()
    assert switch._requested_power is None
    assert switch._requested_state_at is None
    assert switch.is_on is False


@pytest.mark.parametrize("response", ACCEPTED_RESPONSES)
async def test_switch_accepted_control_keeps_requested_state(monkeypatch, response):
    """An accepted switch command records the requested state without a refresh."""
    set_light_state = _patch_set_light_state(monkeypatch, switch_platform, response)
    switch = _switch(monkeypatch)

    await switch.async_turn_off()

    set_light_state.assert_awaited_once_with(switch._login, "switch-1", False)
    switch.coordinator.async_request_refresh.assert_not_awaited()
    switch.schedule_update_ha_state.assert_called_once()
    assert switch._requested_power is False
    assert switch._requested_state_at is not None
    assert switch.is_on is False


async def test_switch_accepted_control_requests_confirm_refresh(monkeypatch):
    """An accepted switch command still debounces a confirming refresh."""
    _patch_set_light_state(
        monkeypatch, switch_platform, {"controlResponses": [{"code": "SUCCESS"}]}
    )
    switch = _switch(monkeypatch)
    debouncer = MagicMock(async_call=AsyncMock())
    monkeypatch.setattr(
        switch_platform,
        "get_account_or_none",
        lambda *_: {"confirm_refresh_debouncer": debouncer},
    )

    await switch.async_turn_on()

    debouncer.async_call.assert_awaited_once()
    assert switch.is_on is True


async def test_light_accepted_control_requests_confirm_refresh(monkeypatch):
    """An accepted light command still debounces a confirming refresh."""
    _patch_set_light_state(
        monkeypatch, light_platform, {"controlResponses": [{"code": "SUCCESS"}]}
    )
    light = _light(monkeypatch)
    debouncer = MagicMock(async_call=AsyncMock())
    monkeypatch.setattr(
        light_platform,
        "get_account_or_none",
        lambda *_: {"confirm_refresh_debouncer": debouncer},
    )

    await light.async_turn_on()

    debouncer.async_call.assert_awaited_once()
    light.coordinator.async_request_refresh.assert_not_awaited()
    assert light.is_on is True


async def test_light_refusal_keeps_prior_requested_state(monkeypatch):
    """A refused light command leaves the last accepted state untouched."""
    set_light_state = _patch_set_light_state(
        monkeypatch, light_platform, {"controlResponses": [{"code": "SUCCESS"}]}
    )
    light = _light(monkeypatch)
    await light.async_turn_on(brightness=128)
    requested_at = light._requested_state_at

    set_light_state.return_value = None
    with pytest.raises(HomeAssistantError, match="Desk Lamp"):
        await light.async_turn_off()

    light.coordinator.async_request_refresh.assert_awaited_once()
    assert light._requested_power is True
    assert light._requested_ha_brightness == 128
    assert light._requested_state_at is requested_at
    assert light.is_on is True


async def test_switch_refusal_keeps_prior_requested_state(monkeypatch):
    """A refused switch command leaves the last accepted state untouched."""
    set_light_state = _patch_set_light_state(
        monkeypatch, switch_platform, {"controlResponses": [{"code": "SUCCESS"}]}
    )
    switch = _switch(monkeypatch)
    await switch.async_turn_on()
    requested_at = switch._requested_state_at

    set_light_state.return_value = None
    with pytest.raises(HomeAssistantError, match="Coffee Maker"):
        await switch.async_turn_off()

    switch.coordinator.async_request_refresh.assert_awaited_once()
    assert switch._requested_power is True
    assert switch._requested_state_at is requested_at
    assert switch.is_on is True
