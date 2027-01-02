"""Repeat/shuffle state synchronization and existing capability policy.

Transport payloads are synthetic; these tests do not establish what a particular
Amazon provider reports or whether Amazon accepts a command.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    RepeatMode,
)
import pytest

from custom_components.alexa_media.media_player import SUPPORT_ALEXA, AlexaClient
from custom_components.alexa_media.switch import RepeatSwitch, ShuffleSwitch


def _mock_playback_api(accepted: bool = True) -> MagicMock:
    """Return an AlexaAPI stand-in with a status-aware mode command."""
    api = MagicMock()
    api._device = SimpleNamespace(
        device_serial_number="SERIAL", _device_type="TEST_DEVICE"
    )
    api._post_request = AsyncMock(return_value=object() if accepted else None)
    return api


@pytest.fixture
def client():
    """Create a network-free client using the real entity properties."""
    login = MagicMock()
    login.email = "test@example.com"
    player = AlexaClient(None, login)
    player._device_serial_number = "SERIAL"
    player._available = True
    player._capabilities = ["MUSIC_SKILL"]
    player.alexa_api = _mock_playback_api(True)
    player.schedule_update_ha_state = MagicMock()
    return player


@pytest.mark.parametrize("initial", [True, False])
def test_repeat_setter_updates_native_mode(client, initial):
    """A switch-side state update must also update the native repeat mode."""
    client._repeat = initial
    client._attr_repeat = RepeatMode.ALL if initial else RepeatMode.OFF

    client.repeat_state = not initial

    assert client.repeat_state is not initial
    assert client.repeat == (RepeatMode.OFF if initial else RepeatMode.ALL)
    client.schedule_update_ha_state.assert_called_once()


@pytest.mark.parametrize(
    ("switch_type", "api_method", "value"),
    [
        (RepeatSwitch, "repeat", True),
        (RepeatSwitch, "repeat", False),
        (ShuffleSwitch, "shuffle", True),
        (ShuffleSwitch, "shuffle", False),
    ],
)
async def test_switch_acknowledged_update(client, switch_type, api_method, value):
    """Preserve the existing truthy-ack path and switch unique IDs."""
    client._repeat = not value
    client._attr_repeat = RepeatMode.OFF if value else RepeatMode.ALL
    client._shuffle = not value
    switch = switch_type(client)
    switch._attr_name = api_method
    switch.schedule_update_ha_state = MagicMock()
    switch.alexa_api = _mock_playback_api(True)
    switch.schedule_update_ha_state = MagicMock()

    await (switch.async_turn_on() if value else switch.async_turn_off())

    switch.alexa_api._post_request.assert_awaited_once_with(
        "/api/np/command",
        data={
            "type": f"{api_method.capitalize()}Command",
            api_method: value,
        },
        query={"deviceSerialNumber": "SERIAL", "deviceType": "TEST_DEVICE"},
    )
    assert switch.unique_id == f"SERIAL_{api_method}"
    assert switch.is_on is value
    if api_method == "repeat":
        assert client.repeat == (RepeatMode.ALL if value else RepeatMode.OFF)
    else:
        assert client.shuffle is value


@pytest.mark.parametrize(
    "switch_type,api_method", [(RepeatSwitch, "repeat"), (ShuffleSwitch, "shuffle")]
)
async def test_switch_rejected_command_requests_refresh(
    client, switch_type, api_method
):
    """An HTTP rejection with no response refreshes instead of inventing state."""
    client.async_update = AsyncMock()
    switch = switch_type(client)
    switch._attr_name = api_method
    switch.alexa_api = _mock_playback_api(False)

    await switch.async_turn_on()

    switch.alexa_api._post_request.assert_awaited_once()
    client.async_update.assert_awaited_once()
    assert client.repeat_state is None
    assert client.shuffle is None


@pytest.mark.parametrize("state", ["PLAYING", "PAUSED", "IDLE"])
@pytest.mark.parametrize("transport", ["SELECTED", "ENABLED", "DISABLED", "HIDDEN"])
async def test_push_transport_capabilities(client, state, transport):
    """Push transport flags, rather than playback state, govern feature bits."""
    client._player_info = {
        "state": state,
        "transport": {"repeat": transport, "shuffle": transport},
    }

    await client.refresh(no_throttle=True)

    supported = transport in ("SELECTED", "ENABLED")
    for feature in (
        MediaPlayerEntityFeature.REPEAT_SET,
        MediaPlayerEntityFeature.SHUFFLE_SET,
    ):
        assert bool(client.supported_features & feature) is supported
    assert client.repeat_state == (transport == "SELECTED" if supported else None)
    assert client.shuffle == (transport == "SELECTED" if supported else None)


@pytest.mark.parametrize("state", ["PLAYING", "PAUSED", "IDLE"])
async def test_poll_preserves_modes_and_advertises_features(client, state):
    """Document the existing workaround for unreliable polled transport flags."""
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client._shuffle = True
    client._api_get_state = AsyncMock(
        return_value={
            "playerInfo": {
                "state": state,
                "transport": {"repeat": "HIDDEN", "shuffle": "DISABLED"},
            }
        }
    )

    await client.refresh(no_throttle=True)

    assert client.repeat == RepeatMode.ALL
    assert client.shuffle is True
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET


@pytest.mark.parametrize(
    "value,mode", [(True, RepeatMode.ALL), (False, RepeatMode.OFF)]
)
async def test_native_commands_share_switch_state(client, value, mode):
    """Native commands retain their existing boolean AlexaPy mapping."""
    await client.async_set_repeat(mode)
    await client.async_set_shuffle(value)

    calls = client.alexa_api._post_request.await_args_list
    assert [call.kwargs["data"] for call in calls] == [
        {"type": "RepeatCommand", "repeat": value},
        {"type": "ShuffleCommand", "shuffle": value},
    ]
    assert client.repeat_state is value
    assert client.repeat == mode
    assert client.shuffle is value


@pytest.mark.parametrize("pushed", ["DISABLED", "HIDDEN", "ENABLED"])
async def test_poll_keeps_push_derived_features(client, pushed):
    """A poll keeps the shuffle/repeat features set by the last push."""
    client._player_info = {
        "state": "PLAYING",
        "transport": {"repeat": pushed, "shuffle": pushed},
    }
    await client.refresh(no_throttle=True)
    after_push = client.supported_features

    client._player_info = None
    client._api_get_state = AsyncMock(
        return_value={
            "playerInfo": {
                "state": "PLAYING",
                "transport": {"repeat": "ENABLED", "shuffle": "ENABLED"},
            }
        }
    )
    await client.refresh(no_throttle=True)

    assert client.supported_features == after_push


@pytest.mark.parametrize("state", ["PLAYING", "IDLE"])
@pytest.mark.parametrize(
    ("shuffle", "repeat"),
    [
        ("DISABLED", "DISABLED"),
        ("HIDDEN", "HIDDEN"),
        ("ENABLED", "ENABLED"),
        ("ENABLED", "DISABLED"),
        ("DISABLED", "ENABLED"),
    ],
)
async def test_without_transport_keeps_push_derived_features(
    client, state, shuffle, repeat
):
    """Polls and pushes without transport restore transport features.

    Shuffle and repeat remain as derived from the last push.
    """
    client._player_info = {
        "state": state,
        "transport": {"repeat": repeat, "shuffle": shuffle},
    }
    await client.refresh(no_throttle=True)
    after_push = client.supported_features
    shuffle_repeat = (
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    restored = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )
    assert bool(after_push & MediaPlayerEntityFeature.REPEAT_SET) is (
        repeat not in ("DISABLED", "HIDDEN")
    )
    assert bool(after_push & MediaPlayerEntityFeature.SHUFFLE_SET) is (
        shuffle not in ("DISABLED", "HIDDEN")
    )
    assert not (after_push & restored)

    def _assert_preserved():
        assert (client.supported_features & shuffle_repeat) == (
            after_push & shuffle_repeat
        )
        assert client.supported_features & restored == restored

    client._player_info = None
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": state}})
    await client.refresh(no_throttle=True)
    _assert_preserved()

    client._player_info = {"state": state}
    await client.refresh(no_throttle=True)
    _assert_preserved()


@pytest.mark.parametrize(
    ("shuffle", "repeat"),
    [
        ("DISABLED", "DISABLED"),
        ("HIDDEN", "HIDDEN"),
        ("ENABLED", "DISABLED"),
        ("DISABLED", "ENABLED"),
    ],
)
async def test_offline_refresh_keeps_shuffle_repeat_until_recovery(
    client, shuffle, repeat
):
    """Offline refresh preserves each shuffle/repeat bit and resets navigation."""
    transport = {
        "repeat": repeat,
        "shuffle": shuffle,
        "next": "DISABLED",
        "previous": "DISABLED",
        "seekForward": "DISABLED",
        "seekBackward": "DISABLED",
    }
    client._player_info = {"state": "PLAYING", "transport": transport}
    await client.refresh(no_throttle=True)
    after_push = client.supported_features
    shuffle_repeat = (
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    restored_navigation = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )
    assert bool(after_push & MediaPlayerEntityFeature.REPEAT_SET) is (
        repeat == "ENABLED"
    )
    assert bool(after_push & MediaPlayerEntityFeature.SHUFFLE_SET) is (
        shuffle == "ENABLED"
    )
    assert not (after_push & restored_navigation)

    def _assert_recovered():
        assert (client.supported_features & shuffle_repeat) == (
            after_push & shuffle_repeat
        )
        assert client.supported_features & restored_navigation == restored_navigation

    client._available = False
    await client.refresh(no_throttle=True)
    _assert_recovered()

    client._available = True
    client._player_info = None
    client._api_get_state = AsyncMock(
        return_value={
            "playerInfo": {
                "state": "PLAYING",
                "transport": {
                    "repeat": "ENABLED",
                    "shuffle": "ENABLED",
                    "next": "ENABLED",
                    "previous": "ENABLED",
                    "seekForward": "ENABLED",
                    "seekBackward": "ENABLED",
                },
            }
        }
    )
    await client.refresh(no_throttle=True)
    _assert_recovered()


async def test_bluetooth_feature_restriction_does_not_become_push_state(client):
    """Transportless polls restore native bits hidden only by Bluetooth."""
    shuffle = MediaPlayerEntityFeature.SHUFFLE_SET
    repeat = MediaPlayerEntityFeature.REPEAT_SET
    client._attr_supported_features = (
        SUPPORT_ALEXA & ~shuffle & ~repeat & ~MediaPlayerEntityFeature.SEEK
    )
    client._push_shuffle_repeat_features = shuffle
    client._player_info = {"state": "IDLE"}
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": "IDLE"}})

    await client.refresh(no_throttle=True)

    assert client.supported_features & shuffle
    assert not client.supported_features & repeat


async def test_native_push_enabled_recovers_previously_disabled_bits(client):
    """A native push can re-enable bits previously removed by a push."""
    shuffle_repeat = (
        MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    client._player_info = {
        "state": "PLAYING",
        "transport": {"repeat": "DISABLED", "shuffle": "DISABLED"},
    }
    await client.refresh(no_throttle=True)
    assert not client.supported_features & shuffle_repeat

    client._player_info = {
        "state": "PLAYING",
        "transport": {"repeat": "ENABLED", "shuffle": "ENABLED"},
    }
    await client.refresh(no_throttle=True)
    assert client.supported_features & shuffle_repeat == shuffle_repeat

    client._player_info = {"state": "PLAYING"}
    await client.refresh(no_throttle=True)
    assert client.supported_features & shuffle_repeat == shuffle_repeat


async def test_bluetooth_poll_keeps_shuffle_repeat_hidden(client):
    """Polls during Bluetooth playback keep restricted controls hidden."""
    shuffle = MediaPlayerEntityFeature.SHUFFLE_SET
    repeat = MediaPlayerEntityFeature.REPEAT_SET
    restricted = shuffle | repeat | MediaPlayerEntityFeature.SEEK
    client._push_shuffle_repeat_features = shuffle
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            }
        ],
        "streamingState": "MUSIC",
    }
    client._api_get_state = AsyncMock(
        return_value={
            "playerInfo": {
                "state": "PLAYING",
                "transport": {
                    "repeat": "ENABLED",
                    "shuffle": "ENABLED",
                    "next": "ENABLED",
                    "previous": "ENABLED",
                    "seekForward": "ENABLED",
                    "seekBackward": "ENABLED",
                },
            }
        }
    )

    await client.refresh(no_throttle=True)
    assert not (client.supported_features & restricted)
    assert client._push_shuffle_repeat_features == shuffle

    client._player_info = {"state": "PLAYING"}
    await client.refresh(no_throttle=True)
    assert not (client.supported_features & restricted)
    assert client._push_shuffle_repeat_features == shuffle

    client._bluetooth_state = {"pairedDeviceList": [], "streamingState": "NONE"}
    client._player_info = {"state": "IDLE"}
    await client.refresh(no_throttle=True)
    assert client.supported_features & shuffle
    assert not client.supported_features & repeat
    assert client.supported_features & MediaPlayerEntityFeature.SEEK


async def test_bluetooth_restriction_survives_skip_api_and_empty_poll(client):
    """Early refresh returns still hide Bluetooth-restricted features."""
    restricted = (
        MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
        | MediaPlayerEntityFeature.SEEK
    )
    client.hass = MagicMock()
    client._get_last_called = MagicMock(return_value=False)
    client._bluetooth_state = {
        "pairedDeviceList": [
            {
                "friendlyName": "Phone",
                "address": "AA:BB",
                "profiles": ["A2DP-SOURCE"],
                "connected": True,
            }
        ],
        "streamingState": "MUSIC",
    }

    await client.refresh(skip_api=True)
    assert not (client.supported_features & restricted)

    client._attr_supported_features = SUPPORT_ALEXA
    client._api_get_state = AsyncMock(return_value={"playerInfo": {"state": None}})
    await client.refresh(no_throttle=True)
    assert not (client.supported_features & restricted)


@pytest.mark.parametrize(
    ("switch_type", "api_method", "state"),
    [(ShuffleSwitch, "shuffle", True), (RepeatSwitch, "repeat", True)],
)
async def test_group_switch_routes_to_parent_and_updates_view(
    client, switch_type, api_method, state
):
    """A grouped member switch targets the parent and updates its own view."""
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(True)
    parent.schedule_update_ha_state = MagicMock()
    client._playing_parent = parent
    client._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    switch = switch_type(client)
    switch._attr_name = api_method
    switch.schedule_update_ha_state = MagicMock()
    switch.alexa_api = _mock_playback_api(True)
    switch.schedule_update_ha_state = MagicMock()

    await switch.async_turn_on() if state else await switch.async_turn_off()

    parent.alexa_api._post_request.assert_awaited_once()
    switch.alexa_api._post_request.assert_not_awaited()
    assert parent.alexa_api._post_request.await_args.kwargs["data"][api_method] is state
    if api_method == "shuffle":
        assert parent.shuffle is state
        assert client.shuffle is state
        assert client._native_shuffle is None
    else:
        assert parent.repeat_state is state
        assert client.repeat_state is state
        assert client.repeat == RepeatMode.ALL
        assert client._native_repeat is None
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    assert client._group_shuffle_repeat_features == (
        parent._effective_shuffle_repeat_features()
    )


async def test_group_switch_without_ack_refreshes_parent_and_member(client):
    """An unacknowledged grouped switch command refreshes both players."""
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(False)
    parent.schedule_update_ha_state = MagicMock()
    parent.async_update = AsyncMock()
    client._playing_parent = parent
    client.async_update = AsyncMock()
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = _mock_playback_api(False)

    await switch.async_turn_on()

    parent.async_update.assert_awaited_once()
    client.async_update.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "args", "parent_method", "parent_state"),
    [
        ("async_set_shuffle", True, "shuffle", "_shuffle"),
        ("async_set_repeat", RepeatMode.ALL, "repeat", "_repeat"),
    ],
)
async def test_group_media_player_mode_commands_target_parent(
    client, method, args, parent_method, parent_state
):
    """Media player shuffle/repeat commands follow the group session owner."""
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(True)
    parent.schedule_update_ha_state = MagicMock()
    client._playing_parent = parent

    await getattr(client, method)(args)

    parent.alexa_api._post_request.assert_awaited_once()
    assert (
        parent.alexa_api._post_request.await_args.kwargs["data"][parent_method] is True
    )
    client.alexa_api._post_request.assert_not_awaited()
    assert getattr(parent, parent_state) is True
    assert getattr(client, parent_state) is True


async def test_nested_group_switch_uses_root_group_and_updates_chain(client):
    """A nested group switch targets the root owner and refreshes member views."""
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(True)
    parent.schedule_update_ha_state = MagicMock()
    root = AlexaClient(None, client._login)
    root.alexa_api = _mock_playback_api(True)
    root.schedule_update_ha_state = MagicMock()
    root.check_login_changes = MagicMock()
    parent._playing_parent = root
    client._playing_parent = parent
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = _mock_playback_api(True)
    switch.schedule_update_ha_state = MagicMock()

    await switch.async_turn_on()

    root.alexa_api._post_request.assert_awaited_once()
    root.check_login_changes.assert_called_once()
    parent.alexa_api._post_request.assert_not_awaited()
    switch.alexa_api._post_request.assert_not_awaited()
    assert root.repeat_state is True
    assert parent.repeat_state is True
    assert client.repeat_state is True
    assert client.repeat == RepeatMode.ALL
    assert parent._native_repeat is None
    assert client._native_repeat is False
    root.schedule_update_ha_state.assert_called_once()
    parent.schedule_update_ha_state.assert_called_once()
    client.schedule_update_ha_state.assert_called()


async def test_nested_group_switch_none_ack_refreshes_root_to_member(client):
    """A failed acknowledgement refreshes the root first, then every member."""
    calls = []
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(False)
    parent.schedule_update_ha_state = MagicMock()
    parent.async_update = AsyncMock(side_effect=lambda: calls.append("parent"))
    root = AlexaClient(None, client._login)
    root.alexa_api = _mock_playback_api(False)
    root.schedule_update_ha_state = MagicMock()
    root.async_update = AsyncMock(side_effect=lambda: calls.append("root"))
    parent._playing_parent = root
    client._playing_parent = parent
    client.async_update = AsyncMock(side_effect=lambda: calls.append("client"))
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = _mock_playback_api(False)
    switch.schedule_update_ha_state = MagicMock()

    await switch.async_turn_on()

    assert calls == ["root", "parent", "client"]


@pytest.mark.parametrize(
    ("method", "argument", "api_method", "parent_state", "child_state"),
    [
        (
            "async_set_shuffle",
            True,
            "shuffle",
            "_shuffle",
            "_shuffle",
        ),
        (
            "async_set_repeat",
            RepeatMode.ALL,
            "repeat",
            "_repeat",
            "_repeat",
        ),
    ],
)
async def test_group_media_command_awaits_owner_before_commit(
    client, method, argument, api_method, parent_state, child_state
):
    """A grouped media command awaits and checks the owner acknowledgement."""
    parent = AlexaClient(None, client._login)
    parent.hass = MagicMock()
    parent.hass.async_create_task = MagicMock()
    parent.alexa_api = _mock_playback_api(True)
    parent.schedule_update_ha_state = MagicMock()
    parent.check_login_changes = MagicMock()
    client._playing_parent = parent
    client.schedule_update_ha_state = MagicMock()

    await getattr(client, method)(argument)

    parent.check_login_changes.assert_called_once()
    parent.hass.async_create_task.assert_not_called()
    parent.alexa_api._post_request.assert_awaited_once()
    assert parent.alexa_api._post_request.await_args.kwargs["data"][api_method] is (
        argument if api_method == "shuffle" else argument == RepeatMode.ALL
    )
    assert getattr(parent, parent_state) is True
    assert getattr(client, child_state) is True
    if api_method == "repeat":
        assert parent.repeat_state is True
        assert client.repeat == RepeatMode.ALL
        assert client._attr_repeat == RepeatMode.ALL


def test_group_command_targets_guard_parent_cycles(client):
    """Nested target resolution terminates when parents point back to a child."""
    parent = AlexaClient(None, client._login)
    client._playing_parent = parent
    parent._playing_parent = client

    assert client._get_group_command_targets() == [client, parent]


async def test_bluetooth_session_only_restriction_without_connected_source(client):
    """A Bluetooth fallback session hides controls without a connected state."""
    client.hass = MagicMock()
    client._get_last_called = MagicMock(return_value=False)
    client._attr_supported_features = SUPPORT_ALEXA
    client._session = {"mediaId": "BluetoothMediaId"}

    await client.refresh(skip_api=True)

    restricted = (
        MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert not client.supported_features & restricted


def test_apply_owner_mode_preserves_inherited_owner_view(client):
    """A late owner mode update keeps its inherited group display separate."""
    client._playing_parent = MagicMock()
    client._native_shuffle = False
    client._shuffle = True
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    client._repeat = True
    client._attr_repeat = RepeatMode.ALL
    client.schedule_update_ha_state = MagicMock()

    client._apply_owner_mode("shuffle", True)
    assert client._group_view_active is True
    client._group_view_active = False
    client._apply_owner_mode("repeat", False)
    assert client._group_view_active is True

    assert client._shuffle is True
    assert client._repeat is True
    assert client._attr_repeat == RepeatMode.ALL
    assert client._native_shuffle is True
    assert client._native_repeat is False
    assert client._native_attr_repeat == RepeatMode.OFF


async def test_late_group_switch_ack_does_not_update_departed_member(client):
    """A member leaving during an awaited switch command keeps its own mode."""
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(True)
    parent.check_login_changes = MagicMock()
    parent.schedule_update_ha_state = MagicMock()
    root = AlexaClient(None, client._login)
    root.alexa_api = _mock_playback_api(True)
    root.schedule_update_ha_state = MagicMock()
    root.check_login_changes = MagicMock()

    async def _ack(*_args, **_kwargs):
        client._playing_parent = None
        return object()

    root.alexa_api._post_request = AsyncMock(side_effect=_ack)
    parent._playing_parent = root
    client._playing_parent = parent
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    client._repeat = False
    client._attr_repeat = RepeatMode.OFF
    client._group_view_active = True
    parent.schedule_update_ha_state = MagicMock()
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.alexa_api = _mock_playback_api(True)
    switch.schedule_update_ha_state = MagicMock()

    await switch.async_turn_on()

    assert client._repeat is False
    assert client._attr_repeat == RepeatMode.OFF
    assert parent._repeat is True
    root.check_login_changes.assert_called_once()


@pytest.mark.parametrize(
    ("method", "argument", "api_method"),
    [
        ("async_set_shuffle", True, "shuffle"),
        ("async_set_repeat", RepeatMode.ALL, "repeat"),
    ],
)
async def test_group_media_command_unacknowledged_refreshes_chain(
    client, method, argument, api_method
):
    """An unacknowledged grouped media command refreshes owner to member."""
    calls = []
    parent = AlexaClient(None, client._login)
    parent.alexa_api = _mock_playback_api(False)
    parent.check_login_changes = MagicMock()
    parent.async_update = AsyncMock(side_effect=lambda: calls.append("parent"))
    root = AlexaClient(None, client._login)
    root.alexa_api = _mock_playback_api(False)
    root.check_login_changes = MagicMock()
    root.async_update = AsyncMock(side_effect=lambda: calls.append("root"))
    root.schedule_update_ha_state = MagicMock()
    parent._playing_parent = root
    client._playing_parent = parent
    client.async_update = AsyncMock(side_effect=lambda: calls.append("client"))
    client._repeat = False
    _attr = RepeatMode.OFF if api_method == "repeat" else None
    if _attr is not None:
        client._attr_repeat = _attr

    await getattr(client, method)(argument)

    assert calls == ["root", "parent", "client"]
    root.alexa_api._post_request.assert_awaited_once()
    if api_method == "repeat":
        assert client._repeat is False
        assert client._attr_repeat == RepeatMode.OFF


def test_group_mode_event_refreshes_matching_switch(client):
    """Grouped mode notifications refresh only matching switches."""
    switch = RepeatSwitch(client)
    switch._attr_name = "repeat"
    switch.schedule_update_ha_state = MagicMock()

    switch._handle_event(
        {"group_mode_change": {"function": "repeat", "serials": ["SERIAL"]}}
    )
    switch.schedule_update_ha_state.assert_called_once()
    switch.schedule_update_ha_state.reset_mock()
    switch._handle_event(
        {"group_mode_change": {"function": "shuffle", "serials": ["SERIAL"]}}
    )
    switch._handle_event(
        {"group_mode_change": {"function": "repeat", "serials": ["OTHER"]}}
    )
    switch.schedule_update_ha_state.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "argument", "native_attr", "display_attr"),
    [
        ("async_set_shuffle", True, "_native_shuffle", "_shuffle"),
        ("async_set_repeat", RepeatMode.ALL, "_native_repeat", "_repeat"),
    ],
)
async def test_standalone_mode_join_during_await_preserves_inherited_view(
    client, method, argument, native_attr, display_attr
):
    """A late group join keeps the inherited display while recording native mode."""
    parent = AlexaClient(None, client._login)
    client._playing_parent = None
    client._get_session_parent = MagicMock(return_value=None)
    client.schedule_update_ha_state = MagicMock()
    setattr(client, display_attr, False)
    client._native_shuffle = False
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    client._dispatch_group_mode_change = MagicMock()

    async def _ack(*_args, **_kwargs):
        client._playing_parent = parent
        client._get_session_parent = MagicMock(return_value=parent)
        return object()

    client.alexa_api._post_request = AsyncMock(side_effect=_ack)
    await getattr(client, method)(argument)

    assert getattr(client, native_attr) is True
    assert getattr(client, display_attr) is False
    assert client._group_view_active is True
    client._dispatch_group_mode_change.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("switch_type", "api_method", "native_attr", "display_attr"),
    [
        (ShuffleSwitch, "shuffle", "_native_shuffle", "_shuffle"),
        (RepeatSwitch, "repeat", "_native_repeat", "_repeat"),
    ],
)
async def test_standalone_switch_join_during_await_preserves_inherited_view(
    client, switch_type, api_method, native_attr, display_attr
):
    """A standalone switch does not overwrite an inherited view after joining."""
    parent = AlexaClient(None, client._login)
    client._get_session_parent = MagicMock(side_effect=lambda: client._playing_parent)
    client.schedule_update_ha_state = MagicMock()
    setattr(client, display_attr, False)
    client._native_shuffle = False
    client._native_repeat = False
    client._native_attr_repeat = RepeatMode.OFF
    client._dispatch_group_mode_change = MagicMock()
    switch = switch_type(client)
    switch._attr_name = api_method
    switch.schedule_update_ha_state = MagicMock()
    switch.alexa_api = _mock_playback_api(True)
    switch.alexa_api._device = SimpleNamespace(
        device_serial_number="SERIAL", _device_type="TEST_DEVICE"
    )

    async def _ack(*_args, **_kwargs):
        client._playing_parent = parent
        return object()

    switch.alexa_api._post_request = AsyncMock(side_effect=_ack)

    await switch.async_turn_on()

    assert getattr(client, native_attr) is True
    assert getattr(client, display_attr) is False
    assert client._group_view_active is True
    client._dispatch_group_mode_change.assert_called_once()


@pytest.mark.parametrize(
    ("switch_property", "state", "display_attr", "expected_mode"),
    [
        ("shuffle", True, "_shuffle", True),
        ("repeat", True, "_repeat", True),
    ],
)
def test_standalone_owner_mode_clears_stale_group_view(
    client, switch_property, state, display_attr, expected_mode
):
    """A confirmed standalone mode drops a stale inherited group view."""
    client._group_view_active = True
    client._group_shuffle_repeat_features = MediaPlayerEntityFeature.REPEAT_SET
    client._push_shuffle_repeat_features = MediaPlayerEntityFeature.SHUFFLE_SET
    client._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    client.schedule_update_ha_state = MagicMock()

    client._apply_owner_mode(switch_property, state)

    assert client._group_view_active is False
    assert client._group_shuffle_repeat_features is None
    assert getattr(client, display_attr) is expected_mode
    assert client.supported_features & MediaPlayerEntityFeature.SHUFFLE_SET
    assert not client.supported_features & MediaPlayerEntityFeature.REPEAT_SET
    client.schedule_update_ha_state.assert_called_once()


@pytest.mark.parametrize(
    ("event", "kept_feature"),
    [
        (
            {
                "dopplerId": {"deviceSerialNumber": "SERIAL"},
                "trackOrderChanged": False,
                "loopMode": "LOOP_QUEUE",
            },
            MediaPlayerEntityFeature.REPEAT_SET,
        ),
        (
            {
                "dopplerId": {"deviceSerialNumber": "SERIAL"},
                "playBackOrder": "SHUFFLE_ALL",
            },
            MediaPlayerEntityFeature.SHUFFLE_SET,
        ),
    ],
)
async def test_grouped_queue_event_initializes_capabilities_from_parent(
    client, event, kept_feature
):
    """First grouped queue event keeps the parent's untouched capability."""
    parent = AlexaClient(None, client._login)
    parent._push_shuffle_repeat_features = (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    client._playing_parent = parent
    client._group_shuffle_repeat_features = None
    client._attr_supported_features = SUPPORT_ALEXA & ~(
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )

    with patch(
        "custom_components.alexa_media.media_player.get_account",
        return_value={"websocket_commands": {"PUSH_MEDIA_CHANGE": object()}},
    ):
        await client._handle_event({"queue_state": event})

    assert client._group_shuffle_repeat_features == (
        MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert client._group_shuffle_repeat_features & kept_feature


@pytest.mark.asyncio
async def test_grouped_mode_state_handles_unexpected_owner_features(client):
    """A non-standard owner capability holder resets group mode bits safely."""
    owner = MagicMock()
    owner._effective_shuffle_repeat_features.return_value = None

    client._set_grouped_mode_state("shuffle", True, owner)

    assert client._group_shuffle_repeat_features == MediaPlayerEntityFeature(0)
    assert not (
        client.supported_features
        & (MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET)
    )
