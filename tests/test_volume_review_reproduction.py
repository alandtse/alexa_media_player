"""Local, synthetic reproductions of missing early observations and late polling."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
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


async def _configured_client(hass, serial=SERIAL):
    client = _client(hass=hass, serial=serial)
    runtime = install_account(hass, EMAIL, {"login_obj": client._login})
    cache = VolumeCache(hass, runtime.config_entry.entry_id)
    await cache.async_load()
    client._volume_cache = cache
    client._device_owner_customer_id = OWNER
    return client, runtime, cache


async def _push_volume(client, level):
    await client._handle_event(
        {
            "player_state": {
                "dopplerId": {"deviceSerialNumber": client.device_serial_number},
                "volumeSetting": level,
            }
        }
    )


@pytest.mark.parametrize("completion_order", [(0, 1), (1, 0)])
async def test_overlapping_polls_accept_newest_started_request(hass, completion_order):
    client, _, cache = await _configured_client(hass)
    started = [asyncio.Event(), asyncio.Event()]
    returned = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def poll(**_kwargs):
        nonlocal calls
        index = calls
        calls += 1
        started[index].set()
        await returned[index].wait()
        return payload([25, 75][index])

    client._api_get_state = AsyncMock(side_effect=poll)
    first = asyncio.create_task(client.refresh(_device(), no_throttle=True))
    await asyncio.wait_for(started[0].wait(), 2)
    second = asyncio.create_task(client.refresh(_device(), no_throttle=True))
    await asyncio.wait_for(started[1].wait(), 2)
    tasks = [first, second]
    for index in completion_order:
        returned[index].set()
        await asyncio.wait_for(tasks[index], 2)
    assert client.volume_level == 0.75
    assert cache.level(OWNER, SERIAL) == 0.75
    await cache.async_close()


async def test_group_poll_does_not_replace_member_push(hass):
    group, runtime, cache = await _configured_client(hass, "GROUP")
    runtime["entities"]["media_player"]["GROUP"] = group
    member = _client(hass=hass, serial="MEMBER")
    other = _client(hass=hass, serial="OTHER")
    for item in (member, other):
        item._volume_cache = cache
        item._device_owner_customer_id = OWNER
        runtime["entities"]["media_player"][item.device_serial_number] = item
    started, returned = asyncio.Event(), asyncio.Event()

    async def poll():
        started.set()
        await returned.wait()
        return {
            "playerInfo": {
                "state": "PLAYING",
                "isPlayingInLemur": True,
                "infoText": {"title": "Group song"},
                "lemurVolume": {
                    "compositeVolume": {"volume": 50},
                    "memberVolume": {"MEMBER": {"volume": 25}, "OTHER": {"volume": 75}},
                },
            }
        }

    group.alexa_api.get_state = AsyncMock(side_effect=poll)
    with (
        patch.object(mp, "async_dispatcher_send", MagicMock()) as send,
        patch.object(mp, "is_http2_enabled", return_value=True),
    ):
        task = asyncio.create_task(
            group.refresh(
                _device("GROUP", clusterMembers=["MEMBER", "OTHER"]), no_throttle=True
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        await _push_volume(member, 0)
        returned.set()
        await asyncio.wait_for(task, 2)
        for call in send.call_args_list:
            event = call.args[2]
            if "parent_state" not in event:
                continue
            target = event["parent_state"]["dopplerId"]["deviceSerialNumber"]
            await {"MEMBER": member, "OTHER": other}[target]._handle_event(event)
    assert member.volume_level == 0
    assert member.media_title == "Group song"
    assert cache.level(OWNER, "MEMBER") == 0
    assert other.volume_level == 0.75
    assert cache.level(OWNER, "OTHER") == 0.75
    # Reusing the old group session is not a new member observation either.
    await member.refresh(_device("MEMBER", parentClusters=["GROUP"]))
    assert member.volume_level == 0
    assert cache.level(OWNER, "MEMBER") == 0
    await cache.async_close()


async def test_command_invalidates_older_poll_but_is_not_observation(hass):
    client, _, cache = await _configured_client(hass)
    await _push_volume(client, 6)
    started, returned = asyncio.Event(), asyncio.Event()

    async def poll():
        started.set()
        await returned.wait()
        return payload(25)

    client.alexa_api.get_state = AsyncMock(side_effect=poll)
    task = asyncio.create_task(client.refresh(_device(), no_throttle=True))
    await asyncio.wait_for(started.wait(), 2)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.05)
    returned.set()
    await asyncio.wait_for(task, 2)
    await hass.async_block_till_done()
    assert client.volume_level == 0.05
    assert cache.level(OWNER, SERIAL) == 0.06
    client.alexa_api.set_volume.assert_awaited_once_with(0.05)
    await cache.async_close()


@pytest.mark.parametrize("mute", [True, False])
async def test_mute_command_invalidates_older_poll(hass, mute):
    client, _, cache = await _configured_client(hass)
    await _push_volume(client, 6)
    client._saved_volume = 0.06
    started, returned = asyncio.Event(), asyncio.Event()

    async def poll():
        started.set()
        await returned.wait()
        return {
            "playerInfo": {
                "state": "PAUSED",
                "volume": {"volume": 25, "muted": not mute},
            }
        }

    client.alexa_api.get_state = AsyncMock(side_effect=poll)
    task = asyncio.create_task(client.refresh(_device(), no_throttle=True))
    await asyncio.wait_for(started.wait(), 2)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_mute_volume(mute)
    returned.set()
    await asyncio.wait_for(task, 2)
    await hass.async_block_till_done()
    assert client.is_volume_muted is mute
    assert cache.level(OWNER, SERIAL) == 0.06
    client.alexa_api.set_volume.assert_awaited_once_with(0 if mute else 0.06)
    await cache.async_close()
