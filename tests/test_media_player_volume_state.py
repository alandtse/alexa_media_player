"""Tests for showing a volume set from Home Assistant at once.

Amazon's push confirming a volume change can take several seconds, and the
push for an earlier change can arrive after a later one. The level we set is
written at once and trusted over disagreeing reports until one confirms it or
PENDING_VOLUME_SECONDS pass.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from test_media_player_edges import SERIAL, _client, _hass_with_account, _track_tasks

from custom_components.alexa_media import media_player as mp


def _volume_push(level: int) -> dict:
    return {
        "player_state": {
            "dopplerId": {"deviceSerialNumber": SERIAL},
            "volumeSetting": level,
        }
    }


async def _set_volume(client, tasks, level: float) -> None:
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(level)
    await asyncio.gather(*tasks)
    tasks.clear()


@pytest.fixture
def setup():
    hass, runtime = _hass_with_account()
    tasks = _track_tasks(hass)
    client = _client(hass=hass)
    runtime["login_obj"] = client._login
    runtime["websocket_commands"] = {"PUSH_AUDIO_PLAYER_STATE": 1}
    client._media_vol_level = 0.30
    return client, tasks


@pytest.mark.asyncio
async def test_set_volume_writes_state_at_once(setup):
    """The new level is written before Amazon's push arrives."""
    client, tasks = setup
    await _set_volume(client, tasks, 0.33)
    assert client.volume_level == pytest.approx(0.33)
    client.async_schedule_update_ha_state.assert_called_once_with()


@pytest.mark.asyncio
async def test_late_push_of_earlier_level_is_ignored(setup):
    """Up then down: the push for the first change must not undo the second."""
    client, tasks = setup
    await _set_volume(client, tasks, 0.33)
    await _set_volume(client, tasks, 0.31)

    await client._handle_event(_volume_push(33))
    assert client.volume_level == pytest.approx(0.31)

    # The confirming push is accepted and ends the wait.
    await client._handle_event(_volume_push(31))
    assert client.volume_level == pytest.approx(0.31)
    assert client._pending_volume is None

    # Later changes made elsewhere come through as before.
    await client._handle_event(_volume_push(45))
    assert client.volume_level == pytest.approx(0.45)


@pytest.mark.asyncio
async def test_disagreeing_push_accepted_after_timeout(setup):
    """If no confirmation comes, reports are trusted again after the timeout."""
    client, tasks = setup
    with patch.object(mp.time, "monotonic", return_value=1000.0):
        await _set_volume(client, tasks, 0.40)
    with patch.object(
        mp.time, "monotonic", return_value=1000.0 + mp.PENDING_VOLUME_SECONDS
    ):
        await client._handle_event(_volume_push(25))
    assert client.volume_level == pytest.approx(0.25)
    assert client._pending_volume is None


@pytest.mark.asyncio
async def test_polled_state_does_not_undo_pending_level(setup):
    """A poll returning the old level keeps the level just set."""
    client, tasks = setup
    await _set_volume(client, tasks, 0.40)
    client._set_attrs({"volume": {"volume": 30, "muted": False}})
    assert client.volume_level == pytest.approx(0.40)

    client._set_attrs({"volume": {"volume": 40, "muted": False}})
    assert client._pending_volume is None
    client._set_attrs({"volume": {"volume": 30, "muted": False}})
    assert client.volume_level == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_no_state_write_without_hass():
    """Without hass the level is still set and nothing is written."""
    client = _client(hass=None)
    with patch.object(mp, "is_http2_enabled", return_value=True):
        await client.async_set_volume_level(0.5)
    assert client.volume_level == pytest.approx(0.5)
    client.async_schedule_update_ha_state.assert_not_called()
