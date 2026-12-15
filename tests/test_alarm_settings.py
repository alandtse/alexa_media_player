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
async def test_select_update_reads_sounds_once(select, mock_client):
    """The sound list is read once, the default sound on every update."""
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
        assert select.current_option == "Simple Alarm"
        assert select.available
        await select.async_update()
        assert select.current_option == "Simple Alarm"

    mock_sounds.assert_awaited_once_with(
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
