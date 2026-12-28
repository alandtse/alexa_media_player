"""Regression tests for missing Alexa volume after Home Assistant restart."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.helpers.restore_state import RestoreEntity
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import media_player as mp
from custom_components.alexa_media.media_player import AlexaClient
from custom_components.alexa_media.volume_cache import (
    VolumeCache,
    _key,
    _store,
    async_remove_volume_cache,
)

ENTITY_ID = "media_player.test_echo"
OWNER = "CUSTOMER"
SERIAL = "SERIAL"


def _client(hass, *, email="test@example.com", serial=SERIAL, owner=OWNER):
    login = MagicMock()
    login.email = email
    login.url = "amazon.com"
    client = AlexaClient(None, login)
    client.hass = hass
    client.entity_id = ENTITY_ID
    client._available = True
    client._device_serial_number = serial
    client._device_owner_customer_id = owner
    client.refresh = AsyncMock()
    client.alexa_api = MagicMock()
    client.alexa_api.set_volume = AsyncMock()
    client.async_update = AsyncMock()
    account = install_account(hass, email)
    client._account_record = MagicMock(return_value=account)
    return client


async def _add(client):
    with patch.object(mp, "async_dispatcher_connect", return_value=MagicMock()):
        await client.async_added_to_hass()


async def _save(client, volume):
    account = client._account_record()
    cache = VolumeCache(client.hass, account.config_entry.entry_id)
    await cache.async_load()
    cache.async_record(OWNER, SERIAL, volume)
    await cache.async_close()


async def test_restore_volume_then_prefer_live_volume(hass, hass_storage):
    """Restore only volume; retain the last true sample through unavailability."""
    original = _client(hass)
    await _add(original)
    assert not isinstance(original, RestoreEntity)
    original._last_message = {"message": "private notification"}
    original._set_attrs({"volume": {"volume": 6, "muted": False}})
    original.available = False
    await original._volume_cache.async_close()
    entry = original._account_record().config_entry
    saved = hass_storage[_store(hass, entry.entry_id).key]
    assert saved["data"] == {"levels": {_key(OWNER, SERIAL): 0.06}}
    assert "private notification" not in json.dumps(saved)
    assert SERIAL not in json.dumps(saved)
    assert OWNER not in json.dumps(saved)

    client = _client(hass)
    await _add(client)
    assert client.available is True
    assert client.volume_level == 0.06
    assert client.extra_state_attributes["volume_level_restored"] is True
    assert client._media_vol_level is None
    assert client._session is None
    client.alexa_api.set_volume.assert_not_called()

    # Missing and malformed live readings must not discard the estimate.
    for volume in (None, True, -1, 101, float("nan"), "loud"):
        client._set_attrs({"volume": {"volume": volume}})
        assert client.volume_level == 0.06
    client._set_attrs({"volume": {"volume": 0, "muted": False}})
    assert client.volume_level == 0
    assert client.extra_state_attributes["volume_level_restored"] is False
    client._set_attrs({"volume": {"volume": 5, "muted": False}})
    assert client.volume_level == 0.05
    assert client._previous_volume is None
    client.alexa_api.set_volume.assert_not_called()
    await client._volume_cache.async_close()


@pytest.mark.parametrize(
    "saved",
    [None, {}, {"levels": []}, []],
)
async def test_missing_or_invalid_storage_remains_unknown(hass, saved):
    """Missing or invalid storage never creates a default level."""
    client = _client(hass)
    entry_id = client._account_record().config_entry.entry_id
    if saved is not None:
        await _store(hass, entry_id).async_save(saved)
    await _add(client)
    assert client.available is True
    assert client.volume_level is None
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_not_called()


@pytest.mark.parametrize(
    "level", [None, True, "0.2", -0.1, 1.1, float("nan"), float("inf")]
)
async def test_invalid_cached_value_rejected(hass, level):
    client = _client(hass)
    cache = VolumeCache(hass, client._account_record().config_entry.entry_id)
    with patch.object(
        cache._store,
        "async_load",
        AsyncMock(return_value={"levels": {_key(OWNER, SERIAL): level}}),
    ):
        await cache.async_load()
    assert cache.level(OWNER, SERIAL) is None


@pytest.mark.parametrize("level", [0, 1, 0.42])
async def test_valid_saved_volume_including_zero(hass, level):
    client = _client(hass)
    await _save(client, level)
    await _add(client)
    assert client.volume_level == level
    assert client.extra_state_attributes["volume_level_restored"] is True
    client.alexa_api.set_volume.assert_not_called()


@pytest.mark.parametrize("live", [0.0, 0.4])
async def test_initial_refresh_takes_precedence_over_saved_volume(hass, live):
    client = _client(hass)
    await _save(client, 0.9)

    async def refresh(_device):
        client._observe_volume(live)

    client.refresh = AsyncMock(side_effect=refresh)
    await _add(client)
    assert client.volume_level == live
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_not_called()
    await client._volume_cache.async_close()


async def test_explicit_volume_command_supersedes_restored_value_but_is_not_observation(
    hass,
):
    client = _client(hass)
    await _save(client, 0.06)
    await _add(client)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.05)
        await hass.async_block_till_done()
    assert client.volume_level == 0.05
    assert client.extra_state_attributes["volume_level_restored"] is False
    client.alexa_api.set_volume.assert_awaited_once_with(0.05)
    assert client._volume_cache.level(OWNER, SERIAL) == 0.06


async def test_estimated_volume_is_not_a_relative_or_unmute_target(hass):
    client = _client(hass)
    await _save(client, 0.9)
    await _add(client)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_volume_down()
        await client.async_volume_up()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()
        assert client._saved_volume is None
        assert client.is_volume_muted is False

        # Relative commands work normally, once we have an observed volume.
        client._observe_volume(0.4)
        await client.async_volume_down()
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(pytest.approx(0.3))
        client.alexa_api.set_volume.reset_mock()
        await client.async_volume_up()
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(pytest.approx(0.4))
        client.alexa_api.set_volume.reset_mock()

        client._observe_volume(0)
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        assert client._saved_volume == 0
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
    await client._volume_cache.async_close()


async def test_no_cross_identity_or_account_restore(hass):
    source = _client(hass)
    await _save(source, 0.9)
    for kwargs in (
        {"serial": "NEW"},
        {"owner": "OTHER"},
        {"email": "other@example.com"},
    ):
        client = _client(hass, **kwargs)
        await _add(client)
        assert client.entity_id == source.entity_id
        assert client.volume_level is None


async def test_cache_shared_and_flushes_on_close_and_removes(hass, hass_storage):
    client = _client(hass)
    await _add(client)
    second = _client(hass, serial="SECOND")
    # Both devices belong to the same runtime entry.
    second._account_record = client._account_record
    await _add(second)
    assert second._volume_cache is client._volume_cache
    client._observe_volume(0.25)
    second._observe_volume(0.65)
    entry = client._account_record().config_entry
    await client._volume_cache.async_close()
    loaded = VolumeCache(hass, entry.entry_id)
    await loaded.async_load()
    assert loaded.level(OWNER, SERIAL) == 0.25
    assert loaded.level(OWNER, "SECOND") == 0.65
    await async_remove_volume_cache(hass, entry)
    assert _store(hass, entry.entry_id).key not in hass_storage


async def test_failed_load_disables_writes(hass):
    cache = VolumeCache(hass, "entry")
    with (
        patch.object(cache._store, "async_load", AsyncMock(side_effect=OSError)),
        patch.object(cache._store, "async_delay_save") as delay,
    ):
        await cache.async_load()
        cache.async_record(OWNER, SERIAL, 0.5)
        delay.assert_not_called()
    assert cache.level(OWNER, SERIAL) is None


async def test_synthetic_volume_not_observed(hass):
    client = _client(hass)
    await _save(client, 0.06)
    await _add(client)
    client._set_attrs({"volume": {"volume": 0}}, observe_volume=False)
    assert client.volume_level == 0.06
    assert client.extra_state_attributes["volume_level_restored"] is True


async def test_push_observation_zero_overrides_cache(hass):
    """The real websocket event path updates and saves even zero."""
    client = _client(hass)
    await _save(client, 0.06)
    await _add(client)
    client.schedule_update_ha_state = MagicMock()
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": SERIAL},
                "volumeSetting": 0,
            }
        }
    )
    assert client.volume_level == 0
    assert client._volume_cache.level(OWNER, SERIAL) == 0
    assert client.extra_state_attributes["volume_level_restored"] is False
    await client._volume_cache.async_close()


async def test_unchanged_observation_does_not_queue_another_save(hass):
    cache = VolumeCache(hass, "entry")
    await cache.async_load()
    with patch.object(cache._store, "async_delay_save") as save:
        cache.async_record(OWNER, SERIAL, 0.5)
        cache.async_record(OWNER, SERIAL, 0.5)
        cache.async_record(OWNER, SERIAL, None)
        save.assert_called_once()
    await cache.async_close()


async def test_mute_with_only_estimate_never_invents_unmute_baseline(hass):
    client = _client(hass)
    await _save(client, 0.9)
    await _add(client)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
        assert client.is_volume_muted is True
        assert client._saved_volume is None
        # No fabricated zero was saved in the absence of a real response.
        assert client._volume_cache.level(OWNER, SERIAL) == 0.9
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()
        assert client.is_volume_muted is True
        # Real zero after the mute cannot establish the pre-mute baseline.
        client._set_attrs({"volume": {"volume": 0, "muted": True}})
        assert client.volume_level == 0
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()
        assert client._saved_volume is None
        assert client.is_volume_muted is True
        # Repeated mute at zero must not invent that baseline either.
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()
        # Manual non-zero adjustment followed by an actual observation permits
        # a new mute cycle with a genuine pre-mute level.
        await client.async_set_volume_level(0.06)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_not_called()

        client._set_attrs({"volume": {"volume": 6, "muted": False}})
        await client.async_mute_volume(True)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0)
        client.alexa_api.set_volume.reset_mock()
        await client.async_mute_volume(False)
        await hass.async_block_till_done()
        client.alexa_api.set_volume.assert_awaited_once_with(0.06)
    await client._volume_cache.async_close()
