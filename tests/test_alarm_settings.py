"""Tests for the ascending alarm switch and the alarm sound select."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.select import AlexaAlarmSoundSelect
from custom_components.alexa_media.switch import AscendingAlarmSwitch

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"
SOUNDS = [
    {"id": "system_alerts_melodic_01", "displayName": "Simple Alarm"},
    {"id": "system_alerts_melodic_02", "displayName": "Morning Bird"},
]


@pytest.fixture
def mock_account_dict():
    """Create a mock account dictionary with one Echo."""
    return {
        "devices": {
            "media_player": {
                SERIAL: {
                    "deviceType": "A3S5BH2HU6VAYF",
                    "softwareVersion": "123456",
                    "capabilities": ["ASCENDING_ALARM_VOLUME", "CUSTOM_ALARM_TONE"],
                    "ascending_alarm": True,
                },
                "OTHER": {"deviceType": "A3S5BH2HU6VAYF", "capabilities": []},
            },
            "switch": {SERIAL: {"ascending_alarm": True}},
        },
        "entities": {
            "media_player": {},
            "switch": {},
            "select": [],
            "smart_switch": [],
            "amazon_kids_switch": [],
        },
        "options": {},
        "login_obj": MagicMock(email=EMAIL),
    }


@pytest.fixture
def mock_hass(mock_account_dict):
    """Create a mock hass object."""
    hass = MagicMock()
    hass.config.as_dict.return_value = {"components": set()}
    install_account(hass, EMAIL, mock_account_dict)
    return hass


def make_client(hass, serial, login):
    """Create a mock media player client."""
    client = MagicMock()
    client.hass = hass
    client.available = True
    client.device_serial_number = serial
    client.unique_id = serial
    client.name = None
    client.device_name = "Kitchen Echo"
    client._login = login
    return client


@pytest.fixture
def mock_client(mock_hass, mock_account_dict):
    """Add a media player for each Echo and return the first."""
    players = mock_account_dict["entities"]["media_player"]
    for serial in mock_account_dict["devices"]["media_player"]:
        players[serial] = make_client(mock_hass, serial, mock_account_dict["login_obj"])
    return players[SERIAL]


@pytest.fixture
def switch(mock_hass, mock_client):
    """Create an ascending alarm switch."""
    entity = AscendingAlarmSwitch(mock_client)
    entity.hass = mock_hass
    entity.async_write_ha_state = MagicMock()
    return entity


@pytest.fixture
def select(mock_hass, mock_client):
    """Create an alarm sound select."""
    entity = AlexaAlarmSoundSelect(mock_client)
    entity.hass = mock_hass
    entity.async_write_ha_state = MagicMock()
    return entity


@pytest.mark.asyncio
async def test_setup_creates_switch_for_echo_that_supports_it(
    mock_hass, mock_client, mock_account_dict
):
    """An Echo that advertises ascending alarm gets the switch before a state is read."""
    from custom_components.alexa_media.switch import async_setup_platform

    del mock_account_dict["devices"]["media_player"][SERIAL]["ascending_alarm"]

    with patch(
        "custom_components.alexa_media.switch.add_devices",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_add_devices:
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    added = mock_add_devices.call_args.args[1]
    assert [entity.unique_id for entity in added] == [f"{SERIAL}_ascending_alarm"]
    added[0].hass = mock_hass
    assert not added[0].available


def test_switch_follows_the_device(switch, mock_client, mock_account_dict):
    """The switch reads the latest refresh and is unavailable without a state."""
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    assert switch.is_on and switch.available
    device["ascending_alarm"] = False
    assert switch.is_on is False and switch.available
    mock_client.available = False
    assert not switch.available
    mock_client.available = True
    del device["ascending_alarm"]
    assert not switch.available


@pytest.mark.asyncio
async def test_switch_turn_off_calls_api(switch, mock_client, mock_account_dict):
    """Turning off sends the device's details and updates the state."""
    with patch(
        "custom_components.alexa_media.switch.AlexaAPI.set_ascending_alarm",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_set:
        await switch.async_turn_off()

    mock_set.assert_awaited_once_with(
        mock_client._login, SERIAL, "A3S5BH2HU6VAYF", False
    )
    assert switch.is_on is False
    switch.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_switch_failure_raises(switch):
    """A failed set raises and keeps the old state."""
    with (
        patch(
            "custom_components.alexa_media.switch.AlexaAPI.set_ascending_alarm",
            new_callable=AsyncMock,
            return_value=False,
        ),
        pytest.raises(HomeAssistantError, match="Kitchen Echo"),
    ):
        await switch.async_turn_off()

    assert switch.is_on is True
    switch.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_setup_creates_select_for_echo_with_alarm_tones(
    mock_hass, mock_client, mock_account_dict
):
    """Only the Echo with custom alarm tones gets the select."""
    from custom_components.alexa_media.select import async_setup_platform

    with (
        patch(
            "custom_components.alexa_media.select.add_devices",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_add_devices,
        patch("custom_components.alexa_media.select.async_get_state"),
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        # Running setup again doesn't add the select twice
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    mock_add_devices.assert_awaited_once()
    added = mock_add_devices.call_args.args[1]
    assert [entity.unique_id for entity in added] == [f"{SERIAL}_alarm_sound"]
    assert mock_account_dict["entities"]["select"] == added


@pytest.mark.asyncio
async def test_select_update_refreshes_sounds(select, mock_client):
    """The sound list and default sound are refreshed on each update."""
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
            # A repeated name is only offered once
            return_value=[*SOUNDS, {"id": "other", "displayName": "Simple Alarm"}],
        ) as mock_sounds,
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            side_effect=[SOUNDS[0], {"id": "other", "displayName": "Simple Alarm"}],
        ) as mock_default,
    ):
        assert not select.available
        await select.async_update()
        assert select.options == ["Simple Alarm", "Morning Bird"]
        assert select.extra_state_attributes["sound_ids"] == {
            **{sound["id"]: sound["displayName"] for sound in SOUNDS},
            "other": "Simple Alarm",
        }
        assert select.current_option == "Simple Alarm"
        assert select.available
        await select.async_update()
        assert select.current_option == "Simple Alarm"

    assert mock_sounds.await_count == 2
    mock_sounds.assert_awaited_with(
        mock_client._login, SERIAL, "A3S5BH2HU6VAYF", "123456"
    )
    assert mock_default.await_count == 2
    mock_default.assert_awaited_with(mock_client._login, SERIAL, "A3S5BH2HU6VAYF")


@pytest.mark.asyncio
async def test_select_option_calls_api(select, mock_client):
    """Selecting a sound sends its id and updates the state."""
    select._sounds = {sound["id"]: sound["displayName"] for sound in SOUNDS}
    select._sound_id = SOUNDS[0]["id"]
    with patch(
        "custom_components.alexa_media.select.AlexaAPI.set_default_notification_sound",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_set:
        await select.async_select_option("Morning Bird")

    mock_set.assert_awaited_once_with(
        mock_client._login, SERIAL, "A3S5BH2HU6VAYF", "system_alerts_melodic_02"
    )
    assert select.current_option == "Morning Bird"
    select.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_select_option_failure_raises(select):
    """A failed set raises and keeps the old sound."""
    select._sounds = {sound["id"]: sound["displayName"] for sound in SOUNDS}
    select._sound_id = SOUNDS[0]["id"]
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.set_default_notification_sound",
            new_callable=AsyncMock,
            return_value=False,
        ),
        pytest.raises(HomeAssistantError, match="Kitchen Echo"),
    ):
        await select.async_select_option("Morning Bird")

    assert select.current_option == "Simple Alarm"
    select.async_write_ha_state.assert_not_called()


def _sound_patches(sounds):
    """Patch the sound-list and default-sound reads."""
    return (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
            side_effect=sounds,
        ),
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            return_value=SOUNDS[0],
        ),
        patch("custom_components.alexa_media.select.async_call_later"),
    )


async def _run_retry(select, mock_later):
    """Fire the pending retry timer and run the task it starts."""
    import asyncio

    select.hass.async_create_task = MagicMock(
        side_effect=lambda coro, *a, **k: asyncio.ensure_future(coro)
    )
    mock_later.call_args.args[2](None)
    select.hass.async_create_task.assert_called_once()
    await select._sounds_retry_task


@pytest.mark.asyncio
async def test_select_failed_first_sound_read_retries_soon(select):
    """A failed first sound-list read is retried in a minute, not at the next poll."""
    from custom_components.alexa_media.select import SOUNDS_RETRY_DELAY

    sounds_patch, default_patch, later_patch = _sound_patches([None, SOUNDS])
    with (
        sounds_patch as mock_sounds,
        default_patch as mock_default,
        later_patch as mock_later,
    ):
        await select.async_update()
        assert not select.available
        mock_later.assert_called_once()
        hass, delay, _retry = mock_later.call_args.args
        assert hass is select.hass
        assert delay == SOUNDS_RETRY_DELAY

        await _run_retry(select, mock_later)

    assert mock_sounds.await_count == 2
    # The retry reads only the sound list; the default sound keeps the normal poll.
    assert mock_default.await_count == 1
    assert select.available
    assert select.options == ["Simple Alarm", "Morning Bird"]
    assert select.current_option == "Simple Alarm"
    select.async_write_ha_state.assert_called_once()
    # A successful read schedules no further retry
    mock_later.assert_called_once()
    assert select._sounds_retries == 0


@pytest.mark.asyncio
async def test_select_sound_read_error_still_retries(select):
    """A sound-list read that raises still schedules the quick retry."""
    sounds_patch, default_patch, later_patch = _sound_patches(
        [RuntimeError("network"), SOUNDS]
    )
    with sounds_patch, default_patch as mock_default, later_patch as mock_later:
        await select.async_update()
        mock_default.assert_awaited_once()
        assert not select.available
        mock_later.assert_called_once()

        await _run_retry(select, mock_later)

    assert select.available
    assert select.options == ["Simple Alarm", "Morning Bird"]


@pytest.mark.asyncio
async def test_select_retry_error_is_logged_and_retried(select):
    """An error in a quick retry is logged, not raised, and the next retry is set."""
    sounds_patch, default_patch, later_patch = _sound_patches(
        [None, RuntimeError("network")]
    )
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()
        await _run_retry(select, mock_later)

    assert mock_later.call_count == 2
    assert not select.available
    select.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_select_sound_retries_are_bounded(select):
    """An Echo that keeps returning no sounds falls back to the 30 minute poll."""
    from custom_components.alexa_media.select import SOUNDS_MAX_RETRIES

    sounds_patch, default_patch, later_patch = _sound_patches(
        [[]] * (SOUNDS_MAX_RETRIES + 3)
    )
    with sounds_patch, default_patch as mock_default, later_patch as mock_later:
        # Updates while a retry is pending don't add a second timer
        await select.async_update()
        await select.async_update()
        assert mock_later.call_count == 1

        for _ in range(SOUNDS_MAX_RETRIES):
            await _run_retry(select, mock_later)

    assert mock_later.call_count == SOUNDS_MAX_RETRIES
    assert mock_default.await_count == 2
    assert not select.available


@pytest.mark.asyncio
async def test_select_successful_update_cancels_pending_retry(select):
    """An update that loads the sound list cancels a retry scheduled earlier."""
    sounds_patch, default_patch, later_patch = _sound_patches([None, SOUNDS])
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()
        mock_later.assert_called_once()
        unsub = mock_later.return_value

        await select.async_update()

    unsub.assert_called_once()
    assert select._sounds_retry_unsub is None
    assert select.available


@pytest.mark.asyncio
async def test_select_removal_cancels_sound_retry(select):
    """Removing the select cancels a pending sound-list retry."""
    sounds_patch, default_patch, later_patch = _sound_patches([None])
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()

    unsub = mock_later.return_value
    await select.async_will_remove_from_hass()
    unsub.assert_called_once()
    await select.async_will_remove_from_hass()
    unsub.assert_called_once()


@pytest.mark.asyncio
async def test_select_removed_during_read_schedules_no_retry(select):
    """A read that ends after the select was removed doesn't start a retry."""

    async def _removed_mid_read(*_args):
        await select.async_will_remove_from_hass()
        return None

    sounds_patch, default_patch, later_patch = _sound_patches(_removed_mid_read)
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()

    mock_later.assert_not_called()


@pytest.mark.asyncio
async def test_select_readded_after_removal_retries_again(select):
    """Adding the select back lets an empty sound list retry again."""
    select.async_schedule_update_ha_state = MagicMock()
    await select.async_will_remove_from_hass()
    await select.async_added_to_hass()

    sounds_patch, default_patch, later_patch = _sound_patches([None])
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()

    mock_later.assert_called_once()


@pytest.mark.asyncio
async def test_select_removal_cancels_inflight_retry_task(select):
    """Removing the select while a retry awaits the API cancels that task."""
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    reads = 0

    async def _slow_second_read(*_args):
        nonlocal reads
        reads += 1
        if reads == 1:
            return None
        started.set()
        await release.wait()
        return SOUNDS

    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
            side_effect=_slow_second_read,
        ),
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            return_value=SOUNDS[0],
        ),
        patch("custom_components.alexa_media.select.async_call_later") as mock_later,
    ):
        await select.async_update()
        mock_later.assert_called_once()

        select.hass.async_create_task = (
            lambda coro, *args, **kwargs: asyncio.ensure_future(coro)
        )
        mock_later.call_args.args[2](None)
        await asyncio.wait_for(started.wait(), timeout=1)
        task = select._sounds_retry_task
        assert task is not None

        await select.async_will_remove_from_hass()

    assert task.cancelled()
    assert select._sounds_retry_task is None
    # The cancelled retry schedules nothing further.
    mock_later.assert_called_once()


@pytest.mark.asyncio
async def test_select_new_retry_replaces_one_still_checking_login(select):
    """A retry cancels an older one whose login check outlasts the delay."""
    import asyncio

    from alexapy import AlexapyLoginError

    checking = asyncio.Event()

    async def _slow_login_check():
        checking.set()
        await asyncio.Event().wait()

    select._login.test_loggedin = AsyncMock(side_effect=_slow_login_check)
    sounds_patch, default_patch, later_patch = _sound_patches(
        [None, AlexapyLoginError("login failed"), AlexapyLoginError("login failed")]
    )
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()
        select.hass.async_create_task = (
            lambda coro, *args, **kwargs: asyncio.ensure_future(coro)
        )
        tasks = []
        for _ in range(2):
            checking.clear()
            mock_later.call_args.args[2](None)
            await asyncio.wait_for(checking.wait(), timeout=1)
            tasks.append(select._sounds_retry_task)

        stale, current = tasks
        assert stale is not current
        assert stale.cancelled()
        assert not current.done()

        await select.async_will_remove_from_hass()

    assert current.cancelled()
    assert select._sounds_retry_task is None


@pytest.mark.asyncio
async def test_select_retry_login_error_reaches_login_handler(select):
    """A login error in a quick retry is handed to _catch_login_errors."""
    from alexapy import AlexapyLoginError

    select._login.test_loggedin = AsyncMock(return_value=False)
    sounds_patch, default_patch, later_patch = _sound_patches(
        [None, AlexapyLoginError("login failed")]
    )
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()
        mock_later.assert_called_once()

        await _run_retry(select, mock_later)

    select._login.test_loggedin.assert_awaited_once()
    assert not select.available


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [True, False])
async def test_retry_task_stays_tracked_until_it_finishes(select, removed):
    """Removal must reach a retry that is still handling a login error."""
    import asyncio

    from alexapy import AlexapyLoginError

    handling = asyncio.Event()
    release = asyncio.Event()

    async def _blocked_login_check():
        handling.set()
        await release.wait()
        return False

    select._login.test_loggedin = AsyncMock(side_effect=_blocked_login_check)
    sounds_patch, default_patch, later_patch = _sound_patches(
        [None, AlexapyLoginError("login failed")]
    )
    with sounds_patch, default_patch, later_patch as mock_later:
        await select.async_update()
        select.hass.async_create_task = (
            lambda coro, *args, **kwargs: asyncio.ensure_future(coro)
        )
        mock_later.call_args.args[2](None)
        await asyncio.wait_for(handling.wait(), timeout=1)
        task = select._sounds_retry_task
        assert task is not None

        if removed:
            await select.async_will_remove_from_hass()
        else:
            release.set()
            await task

    assert task.cancelled() is removed
    assert select._sounds_retry_task is None


@pytest.mark.asyncio
async def test_alarm_sound_catalog_refresh_replaces_removed_ids(select, mock_client):
    select._sounds = {"old": "Old sound"}
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
            side_effect=[[{"id": "new", "displayName": "New sound"}], None],
        ),
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        await select.async_update()
        assert select.extra_state_attributes["sound_ids"] == {"new": "New sound"}
        await select.async_update()
        assert select.extra_state_attributes["sound_ids"] == {"new": "New sound"}


@pytest.mark.asyncio
async def test_default_sound_refresh_survives_catalog_error(select, mock_client):
    select._sounds = {sound["id"]: sound["displayName"] for sound in SOUNDS}
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            side_effect=TimeoutError,
        ),
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            return_value=SOUNDS[1],
        ) as default,
    ):
        await select.async_update()
    default.assert_awaited_once()
    assert select.current_option == "Morning Bird"
