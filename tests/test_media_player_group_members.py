"""Tests for group_members on speaker groups, stereo pairs and their members.

Amazon reports a speaker group or stereo/subwoofer pair as its own device with
clusterMembers. Without group_members, a frontend shows the group and every
member as separate players, all playing the same song.
"""

from unittest.mock import MagicMock

from homeassistant.components.media_player import ATTR_GROUP_MEMBERS
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.const import (
    ATTR_SPEAKER_GROUP_MEMBERS,
    DATA_ALEXAMEDIA,
)
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.media_player import AlexaClient

EMAIL = "test@example.com"
PAIR = "PAIR_SERIAL"
SPEAKER = "SPEAKER_SERIAL"
SUB = "SUB_SERIAL"
EVERYWHERE = "EVERYWHERE_SERIAL"
OTHER = "OTHER_SERIAL"


def _player_info(state):
    """Return an np/player playerInfo payload."""
    return {
        "state": state,
        "mediaId": "queue:1",
        "infoText": {"title": "Song", "subText1": "Artist", "subText2": "Album"},
        "progress": {"mediaProgress": 10, "mediaLength": 200},
        "volume": {"muted": False, "volume": 20},
    }


def _make_client(hass, serial, entity_id, parent_clusters=None, cluster_members=None):
    """Create an AlexaClient registered under the account, with no network."""
    login = MagicMock()
    login.email = EMAIL
    client = AlexaClient(None, login)
    client.hass = hass
    client.entity_id = entity_id
    client._device_serial_number = serial
    client._device_name = serial
    client._available = True
    client._capabilities = ["MUSIC_SKILL"]
    client._parent_clusters = parent_clusters or []
    client._cluster_members = cluster_members or []
    client.schedule_update_ha_state = MagicMock()
    get_account(hass, EMAIL)["entities"]["media_player"][serial] = client
    return client


@pytest.fixture
def hass():
    """Return a mock hass holding one Alexa account."""
    mock_hass = MagicMock()
    install_account(mock_hass, EMAIL, {"entities": {"media_player": {}}})
    return mock_hass


@pytest.fixture
def pair(hass):
    """Return a playing stereo/subwoofer pair of a speaker and a sub."""
    client = _make_client(
        hass, PAIR, "media_player.kitchen_pair", cluster_members=[SPEAKER, SUB]
    )
    client._media_player_state = "PLAYING"
    return client


@pytest.fixture
def speaker(hass):
    """Return the Echo speaker in the pair."""
    return _make_client(hass, SPEAKER, "media_player.echo", parent_clusters=[PAIR])


@pytest.fixture
def sub(hass):
    """Return the Echo Sub in the pair."""
    return _make_client(hass, SUB, "media_player.echo_sub", parent_clusters=[PAIR])


async def _pair_reports(pair, member, state):
    """Put the pair in a state and send it to the member, as the pair does."""
    pair._media_player_state = state
    pair._session = _player_info(state)
    payload = pair._make_dispatcher_data(pair._session, member.device_serial_number)
    await member._handle_event({"parent_state": payload})


@pytest.mark.usefixtures("speaker", "sub")
def test_pair_lists_itself_then_members(pair):
    """The pair leads its own group, followed by its members."""
    assert pair.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("speaker", "sub")
def test_pair_reports_group_members_attribute(pair):
    """The group_members attribute carries the list without join support."""
    assert not pair.support_grouping
    assert pair.extra_state_attributes[ATTR_GROUP_MEMBERS] == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("pair", "sub")
def test_ungrouped_player_has_no_group_members_attribute(speaker):
    """A player that is not grouped does not report the attribute."""
    assert ATTR_GROUP_MEMBERS not in speaker.extra_state_attributes


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["PLAYING", "PAUSED"])
async def test_member_lists_the_pair_it_follows(pair, speaker, sub, state):
    """A member following its pair reports the pair's group, pair first."""
    await _pair_reports(pair, speaker, state)

    assert speaker.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]
    assert sub.group_members is None


@pytest.mark.usefixtures("pair", "sub")
def test_member_on_its_own_has_no_group(speaker):
    """A member that is not following a group is not grouped."""
    speaker._session = _player_info("PLAYING")

    assert speaker.group_members is None


@pytest.mark.usefixtures("speaker", "sub")
def test_paused_pair_lists_its_members(pair):
    """A paused pair still holds its members' session."""
    pair._media_player_state = "PAUSED"

    assert pair.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("sub")
@pytest.mark.parametrize("state", ["IDLE", None])
def test_idle_group_does_not_claim_member_playing_alone(pair, speaker, state):
    """An idle pair leaves a speaker playing its own song ungrouped."""
    pair._media_player_state = state
    speaker._media_player_state = "PLAYING"
    speaker._session = _player_info("PLAYING")

    assert pair.group_members is None
    assert speaker.group_members is None


def test_unavailable_group_has_no_group(pair, speaker):
    """An offline pair does not group its members."""
    pair._available = False

    assert pair.group_members is None


@pytest.mark.asyncio
async def test_member_drops_group_that_went_idle(pair, speaker):
    """A member stops listing a group that is idle before telling the member."""
    await _pair_reports(pair, speaker, "PLAYING")
    pair._media_player_state = "IDLE"

    assert speaker.group_members is None


def test_disabled_member_is_skipped(pair, speaker, sub):
    """A disabled entity keeps its entity_id but has no state to group."""
    speaker.add_to_platform_abort()

    assert speaker.entity_id == "media_player.echo"
    assert pair.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo_sub",
    ]


@pytest.mark.asyncio
async def test_member_does_not_list_disabled_group(pair, speaker):
    """A member never leads its list with a disabled group entity."""
    await _pair_reports(pair, speaker, "PLAYING")
    pair.add_to_platform_abort()

    assert speaker.group_members is None


def test_member_disabled_after_setup_is_skipped(pair, speaker, sub):
    """Disabling at runtime keeps hass and entity_id but disables the entry."""
    speaker.registry_entry = MagicMock(disabled=True)

    assert pair.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo_sub",
    ]


@pytest.mark.asyncio
async def test_member_does_not_list_group_disabled_after_setup(pair, speaker):
    """A member drops a group disabled at runtime with a retained state."""
    await _pair_reports(pair, speaker, "PLAYING")
    pair.registry_entry = MagicMock(disabled=True)

    assert speaker.group_members is None


def _make_multiroom(hass, pair):
    """Return a multi-room group that contains the pair and another speaker."""
    pair._parent_clusters = [EVERYWHERE]
    _make_client(hass, OTHER, "media_player.office", parent_clusters=[EVERYWHERE])
    return _make_client(
        hass, EVERYWHERE, "media_player.everywhere", cluster_members=[PAIR, OTHER]
    )


NESTED_LIST = [
    "media_player.everywhere",
    "media_player.kitchen_pair",
    "media_player.office",
    "media_player.echo",
    "media_player.echo_sub",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["PLAYING", "PAUSED"])
async def test_nested_chain_reports_one_list(hass, pair, speaker, sub, state):
    """The top group, the pair and the pair's speakers all report one list."""
    everywhere = _make_multiroom(hass, pair)
    office = get_account(hass, EMAIL)["entities"]["media_player"][OTHER]

    await _pair_reports(everywhere, pair, state)
    await _pair_reports(everywhere, office, state)
    await _pair_reports(pair, speaker, state)
    await _pair_reports(pair, sub, state)

    for player in (everywhere, pair, office, speaker, sub):
        assert player.group_members == NESTED_LIST


@pytest.mark.asyncio
async def test_pair_on_its_own_keeps_speakers_out_of_larger_group(
    hass, pair, speaker, sub
):
    """An active larger group does not claim speakers of an independent pair."""
    everywhere = _make_multiroom(hass, pair)
    everywhere._media_player_state = "PLAYING"
    await _pair_reports(pair, speaker, "PLAYING")

    assert everywhere.group_members == NESTED_LIST[:3]
    assert speaker.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.asyncio
async def test_nested_chain_lists_each_player_once(hass, pair, speaker, sub):
    """A speaker listed by both levels appears once."""
    everywhere = _make_multiroom(hass, pair)
    everywhere._cluster_members = [PAIR, OTHER, SPEAKER]

    await _pair_reports(everywhere, pair, "PLAYING")
    await _pair_reports(pair, speaker, "PLAYING")

    assert speaker.group_members == NESTED_LIST
    assert everywhere.group_members == NESTED_LIST


@pytest.mark.asyncio
async def test_nested_chain_skips_disabled_pair(hass, pair, speaker, sub):
    """A disabled pair is left out while its speakers stay grouped."""
    everywhere = _make_multiroom(hass, pair)
    await _pair_reports(everywhere, pair, "PLAYING")
    await _pair_reports(pair, speaker, "PLAYING")
    pair.registry_entry = MagicMock(disabled=True)

    expected = [entity for entity in NESTED_LIST if "kitchen_pair" not in entity]
    assert speaker.group_members == expected
    assert everywhere.group_members == expected


@pytest.mark.usefixtures("speaker", "sub")
def test_pair_in_multiroom_group_lists_itself_when_on_its_own(hass, pair):
    """A pair playing by itself keeps its own list despite belonging to a group."""
    _make_multiroom(hass, pair)

    assert pair.group_members == [
        "media_player.kitchen_pair",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("speaker")
def test_unregistered_member_is_skipped(pair):
    """A member with no entity yet is left out instead of failing."""
    assert pair.group_members == ["media_player.kitchen_pair", "media_player.echo"]


def test_group_without_known_members_has_no_group(pair, speaker):
    """A group none of whose members have entities reports nothing."""
    speaker.entity_id = None

    assert pair.group_members is None


@pytest.mark.usefixtures("speaker", "sub")
def test_group_not_added_to_hass_has_no_group(pair):
    """Before the group entity is added it has no entity id to lead with."""
    pair.entity_id = None

    assert pair.group_members is None


def test_group_without_hass_has_no_group(pair):
    """An entity that is not attached to hass reports nothing."""
    pair.hass = None

    assert pair.group_members is None


# speaker_group_members lists a group's speakers whether or not it is playing.


@pytest.mark.usefixtures("speaker", "sub")
@pytest.mark.parametrize("state", ["IDLE", "PLAYING", "PAUSED"])
def test_speaker_group_members_lists_pair_speakers_in_any_state(pair, state):
    """A pair lists its speakers while idle, playing or paused."""
    pair._media_player_state = state

    assert pair.speaker_group_members == ["media_player.echo", "media_player.echo_sub"]


@pytest.mark.usefixtures("speaker", "sub")
def test_idle_group_reports_speaker_group_members_attribute(pair):
    """An idle group reports its speakers but no group_members."""
    pair._media_player_state = "IDLE"

    attributes = pair.extra_state_attributes
    assert ATTR_GROUP_MEMBERS not in attributes
    assert attributes[ATTR_SPEAKER_GROUP_MEMBERS] == [
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("pair", "sub")
def test_speaker_has_no_speaker_group_members_attribute(speaker):
    """A single speaker is not a group and reports no speakers."""
    assert speaker.speaker_group_members is None
    assert ATTR_SPEAKER_GROUP_MEMBERS not in speaker.extra_state_attributes


@pytest.mark.usefixtures("speaker", "sub")
def test_multiroom_group_expands_nested_pair_to_its_speakers(hass, pair):
    """A pair inside a group is listed as its speakers, not as the pair."""
    everywhere = _make_multiroom(hass, pair)
    everywhere._media_player_state = "IDLE"

    assert everywhere.speaker_group_members == [
        "media_player.office",
        "media_player.echo",
        "media_player.echo_sub",
    ]


@pytest.mark.usefixtures("speaker")
def test_speaker_group_members_skips_disabled_speaker(pair, sub):
    """A disabled speaker is left out of the group's speakers."""
    sub.registry_entry = MagicMock(disabled=True)

    assert pair.speaker_group_members == ["media_player.echo"]


@pytest.mark.usefixtures("speaker")
def test_speaker_group_members_skips_unregistered_speaker(pair):
    """A speaker with no entity yet is left out instead of failing."""
    assert pair.speaker_group_members == ["media_player.echo"]


def test_speaker_group_members_none_when_no_speaker_is_known(pair):
    """A group none of whose speakers have entities reports nothing."""
    assert pair.speaker_group_members is None
    assert ATTR_SPEAKER_GROUP_MEMBERS not in pair.extra_state_attributes


@pytest.mark.usefixtures("speaker", "sub")
def test_speaker_group_members_without_hass(pair):
    """An entity that is not attached to hass reports nothing."""
    pair.hass = None

    assert pair.speaker_group_members is None


@pytest.mark.usefixtures("speaker", "sub")
def test_speaker_group_members_survives_a_membership_loop(hass, pair):
    """A group that lists itself or repeats a member does not loop forever."""
    pair._cluster_members = [PAIR, SPEAKER, SPEAKER, SUB]

    assert pair.speaker_group_members == ["media_player.echo", "media_player.echo_sub"]


def test_speaker_group_members_follows_refreshed_membership(hass, pair, speaker):
    """A speaker added to the group in the Alexa app shows up after refresh."""
    assert pair.speaker_group_members == ["media_player.echo"]

    _make_client(hass, SUB, "media_player.echo_sub", parent_clusters=[PAIR])
    pair._cluster_members = [SPEAKER, SUB]

    assert pair.speaker_group_members == ["media_player.echo", "media_player.echo_sub"]


@pytest.mark.usefixtures("sub")
def test_added_speaker_rewrites_its_groups(hass, pair, speaker):
    """A speaker added after its groups makes them report it, pair and up."""
    everywhere = _make_multiroom(hass, pair)
    for group in (pair, everywhere):
        group.schedule_update_ha_state.reset_mock()

    speaker._update_parent_groups()

    pair.schedule_update_ha_state.assert_called_once_with()
    everywhere.schedule_update_ha_state.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.usefixtures("sub")
async def test_removed_speaker_leaves_its_groups(hass, pair, speaker):
    """A removed speaker drops out of its pair's and group's lists."""
    everywhere = _make_multiroom(hass, pair)
    speaker._listener = MagicMock()
    for group in (pair, everywhere):
        group.schedule_update_ha_state.reset_mock()

    await speaker.async_will_remove_from_hass()

    pair.schedule_update_ha_state.assert_called_once_with()
    everywhere.schedule_update_ha_state.assert_called_once_with()
    assert "media_player.echo" not in everywhere.speaker_group_members
    assert everywhere.speaker_group_members == [
        "media_player.office",
        "media_player.echo_sub",
    ]


def test_update_parent_groups_without_account(hass, pair, speaker):
    """A speaker whose account is gone rewrites no group."""
    speaker._login.email = "gone@example.com"
    pair.schedule_update_ha_state.reset_mock()

    speaker._update_parent_groups()

    pair.schedule_update_ha_state.assert_not_called()
