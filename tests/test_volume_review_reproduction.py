"""Local, synthetic reproductions of missing early observations and late polling."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from runtime_test_helpers import install_account
from test_media_player_edges import EMAIL, SERIAL, _client, _device

from custom_components.alexa_media import media_player as mp
from custom_components.alexa_media.volume_cache import VolumeCache

OWNER = "CUSTOMER"


async def assert_restart_restores(hass, runtime, expected):
    """Model fresh entity startup with Alexa omitting its current volume."""
    runtime.pop("volume_cache", None)
    restarted = _client(hass=hass)
    restarted._device = _device()
    restarted.alexa_api.get_state = AsyncMock(
        return_value={"playerInfo": {"state": "PAUSED"}}
    )
    runtime["login_obj"] = restarted._login
    with patch.object(mp, "async_dispatcher_connect", return_value=MagicMock()):
        await restarted.async_added_to_hass()
    assert restarted.available is True
    assert restarted.volume_level == expected
    assert restarted.extra_state_attributes["volume_level_restored"] is True
    restarted.alexa_api.set_volume.assert_not_called()
    await restarted._volume_cache.async_close()


def payload(level):
    return {
        "playerInfo": {"state": "PAUSED", "volume": {"volume": level, "muted": False}}
    }


async def test_early_real_api_read_before_entity_registration(hass):
    client = _client()
    client._device = _device()
    client.alexa_api.get_state = AsyncMock(return_value=payload(6))
    await client.init(client._device)
    assert client.volume_level == 0.06
    assert client._volume_cache is None
    client.hass = hass
    runtime = install_account(hass, EMAIL, {"login_obj": client._login})
    # The normal refresh is throttled because init read the API immediately before it.
    with patch.object(mp, "async_dispatcher_connect", return_value=MagicMock()):
        await client.async_added_to_hass()
    assert client.alexa_api.get_state.await_count == 1
    assert client.volume_level == 0.06
    await client._volume_cache.async_close()
    loaded = VolumeCache(hass, runtime.config_entry.entry_id)
    await loaded.async_load()
    assert loaded.level(OWNER, SERIAL) == 0.06
    await assert_restart_restores(hass, runtime, 0.06)


async def test_refresh_response_must_not_overwrite_a_newer_push(hass):
    client = _client(hass=hass)
    runtime = install_account(hass, EMAIL, {"login_obj": client._login})
    cache = VolumeCache(hass, runtime.config_entry.entry_id)
    await cache.async_load()
    client._volume_cache = cache
    client._device_owner_customer_id = OWNER
    poll_started = asyncio.Event()
    allow_poll_return = asyncio.Event()

    async def old_poll():
        poll_started.set()
        await allow_poll_return.wait()
        return payload(25)

    client.alexa_api.get_state = AsyncMock(side_effect=old_poll)
    task = asyncio.create_task(client.refresh(_device(), no_throttle=True))
    await asyncio.wait_for(poll_started.wait(), 2)
    try:
        await client._handle_event(
            {
                "player_state": {
                    "dopplerId": {"deviceSerialNumber": SERIAL},
                    "volumeSetting": 0,
                }
            }
        )
        assert client.volume_level == 0
        assert cache.level(OWNER, SERIAL) == 0
    finally:
        allow_poll_return.set()
        await asyncio.wait_for(task, 2)
    await cache.async_close()
    loaded = VolumeCache(hass, runtime.config_entry.entry_id)
    await loaded.async_load()
    assert loaded.level(OWNER, SERIAL) == 0
    assert client.volume_level == 0
    await assert_restart_restores(hass, runtime, 0)
