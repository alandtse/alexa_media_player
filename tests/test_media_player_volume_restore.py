"""Regression tests for missing Alexa volume after Home Assistant restart."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.media_player.const import ATTR_MEDIA_VOLUME_LEVEL
from homeassistant.core import State
from homeassistant.helpers.restore_state import RestoreEntity
import pytest
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.alexa_media import media_player as mp
from custom_components.alexa_media.media_player import AlexaClient

ENTITY_ID = "media_player.test_echo"


def _client(hass):
    login = MagicMock()
    login.email = "test@example.com"
    login.url = "amazon.com"
    client = AlexaClient(None, login)
    client.hass = hass
    client.entity_id = ENTITY_ID
    client._available = True
    client.refresh = AsyncMock()
    client.alexa_api = MagicMock()
    client.alexa_api.set_volume = AsyncMock()
    client._account_record = MagicMock(return_value=None)
    client.async_update = AsyncMock()
    return client


async def _add(client):
    with patch.object(mp, "async_dispatcher_connect", return_value=MagicMock()):
        await client.async_added_to_hass()


async def test_restore_volume_from_ha_state_then_prefer_live_volume(hass):
    """Restore the actual HA cache, without mutating the Echo or its session."""
    mock_restore_cache(
        hass, [State(ENTITY_ID, "idle", {ATTR_MEDIA_VOLUME_LEVEL: 0.06})]
    )
    client = _client(hass)
    assert isinstance(client, RestoreEntity)
    await _add(client)

    assert client.available is True
    assert client.volume_level == 0.06
    assert client.extra_state_attributes["volume_level_restored"] is True
    assert client._media_vol_level is None
    assert client._session is None
    client.alexa_api.set_volume.assert_not_called()

    # The normal Alexa refresh path reports a genuine zero, not unknown.
    client._set_attrs({"volume": {"volume": 0, "muted": False}})
    assert client.volume_level == 0
    assert client.extra_state_attributes["volume_level_restored"] is False

    client._set_attrs({"volume": {"volume": 5, "muted": False}})
    assert client.volume_level == 0.05
    assert client._previous_volume is None
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_not_called()


@pytest.mark.parametrize(
    "saved",
    [
        None,
        {},
        {"volume_level": None},
        {"volume_level": True},
        {"volume_level": "0.2"},
        {"volume_level": -0.1},
        {"volume_level": 1.1},
        {"volume_level": float("nan")},
        {"volume_level": float("inf")},
    ],
)
async def test_missing_or_invalid_saved_volume_remains_unknown(hass, saved):
    """Never default unknown or malformed cache values to a volume."""
    if saved is not None:
        mock_restore_cache(hass, [State(ENTITY_ID, "idle", saved)])
    client = _client(hass)
    await _add(client)
    assert client.available is True
    assert client.volume_level is None
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_not_called()


@pytest.mark.parametrize("level", [0, 1, 0.42])
async def test_valid_saved_volume_including_zero(hass, level):
    mock_restore_cache(
        hass, [State(ENTITY_ID, "idle", {ATTR_MEDIA_VOLUME_LEVEL: level})]
    )
    client = _client(hass)
    await _add(client)
    assert client.volume_level == level
    assert client.extra_state_attributes["volume_level_restored"] is True
    client.alexa_api.set_volume.assert_not_called()


@pytest.mark.parametrize("live", [0.0, 0.4])
async def test_initial_refresh_takes_precedence_over_saved_volume(hass, live):
    mock_restore_cache(hass, [State(ENTITY_ID, "idle", {ATTR_MEDIA_VOLUME_LEVEL: 0.9})])
    client = _client(hass)

    async def refresh(_device):
        client._media_vol_level = live

    client.refresh = AsyncMock(side_effect=refresh)
    await _add(client)
    assert client.volume_level == live
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_not_called()


async def test_explicit_volume_command_supersedes_restored_value(hass):
    mock_restore_cache(
        hass, [State(ENTITY_ID, "idle", {ATTR_MEDIA_VOLUME_LEVEL: 0.06})]
    )
    client = _client(hass)
    await _add(client)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.05)
        await hass.async_block_till_done()
    assert client.volume_level == 0.05
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_awaited_once_with(0.05)


async def test_estimated_volume_is_not_a_mute_or_unmute_target(hass):
    mock_restore_cache(
        hass, [State(ENTITY_ID, "idle", {ATTR_MEDIA_VOLUME_LEVEL: 0.06})]
    )
    client = _client(hass)
    await _add(client)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(True)
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()
        assert client._saved_volume is None
        assert client.is_volume_muted is False

        # When Amazon reports real zero, even zero is a valid unmute target.
        client._set_attrs({"volume": {"volume": 0, "muted": False}})
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        assert client._saved_volume == 0
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
