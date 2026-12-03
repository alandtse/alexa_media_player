"""Tests for the Alexa routine buttons."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

from aiohttp import ClientError
from alexapy import AlexapyConnectionError, AlexapyLoginError
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.button import (
    AlexaRoutineButton,
    async_setup_platform,
)
from custom_components.alexa_media.const import DATA_ALEXAMEDIA

EMAIL = "test@example.com"  # noqa: S105
BUTTON = "custom_components.alexa_media.button"
SHADOWING_ROUTINES = [
    {"automationId": "amzn1.alexa.automation.4", "name": "GOOD MORNING"},
    {
        "automationId": "amzn1.alexa.automation.4",
        "name": "Wake up",
        "triggers": [
            {"type": "CustomUtterance", "payload": {"utterance": "good morning"}}
        ],
    },
]


def _client(**attributes):
    """Create a mock media player client."""
    client = MagicMock(**{"available": True, "device_family": "ECHO", **attributes})
    client.alexa_api.run_routine = AsyncMock()
    return client


async def _hang(_login):
    """Wait forever, like a routine fetch that never returns."""
    await asyncio.Event().wait()


@pytest.fixture
def mock_account_dict():
    """Create a mock account dictionary."""
    return {
        "login_obj": MagicMock(email=EMAIL),
        "config_entry": MagicMock(entry_id="test-entry"),
        "devices": {"media_player": {}},
        "entities": {"media_player": {}, "button": {}},
        "options": {"queue_delay": 3.0},
    }


@pytest.fixture
def mock_hass(mock_account_dict):
    """Create a mock hass object."""
    hass = MagicMock()
    install_account(hass, EMAIL, mock_account_dict)
    return hass


@pytest.fixture
def automations():
    """Return the routines, with the second one turned off in the Alexa app."""
    return [
        {
            "automationId": "amzn1.alexa.automation.1",
            "name": "Good morning",
            "status": "ENABLED",
        },
        {
            "automationId": "amzn1.alexa.automation.2",
            "name": "Old routine",
            "status": "DISABLED",
        },
        {"automationId": "amzn1.alexa.automation.3", "name": None, "status": "ENABLED"},
        {"name": "No id", "status": "ENABLED"},
        "not a routine",
    ]


@pytest.fixture
def echo(mock_account_dict):
    """Add an available Echo to the account."""
    client = _client()
    mock_account_dict["entities"]["media_player"]["ECHO"] = client
    return client


@pytest.fixture
def button(mock_account_dict):
    """Create the button of the first routine."""
    button = AlexaRoutineButton(
        mock_account_dict,
        mock_account_dict["config_entry"],
        "amzn1.alexa.automation.1",
        "Good morning",
    )
    button.hass = MagicMock()
    return button


@pytest.fixture
def mock_get_automations(automations):
    """Patch the routine fetch."""
    with patch(
        f"{BUTTON}.AlexaAPI.get_automations",
        new_callable=AsyncMock,
        return_value=automations,
    ) as mock:
        yield mock


@pytest.fixture
def mock_add_devices():
    """Patch adding entities."""
    with patch(
        f"{BUTTON}.add_devices", new_callable=AsyncMock, return_value=True
    ) as mock:
        yield mock


@pytest.fixture
def mock_relogin():
    """Patch the relogin report."""
    with patch(f"{BUTTON}.report_relogin_required") as mock:
        yield mock


@pytest.mark.asyncio
async def test_setup_creates_button_per_enabled_routine(
    mock_hass, mock_account_dict, mock_get_automations, mock_add_devices
):
    """Enabled, named routines get a button, once."""
    assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
    await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    buttons = mock_account_dict["entities"]["button"]
    assert list(buttons) == ["amzn1.alexa.automation.1"]
    button = buttons["amzn1.alexa.automation.1"]
    assert button.unique_id == "test-entry_routine_amzn1.alexa.automation.1"
    assert button.name == "Good morning"
    assert button.device_info["identifiers"] == {("alexa_media", "account_test-entry")}
    assert button.entity_category is EntityCategory.CONFIG
    assert mock_add_devices.call_args_list[0].args[1] == [button]
    assert mock_add_devices.call_args_list[1].args[1] == []


@pytest.mark.asyncio
async def test_setup_keeps_no_buttons_when_adding_fails(
    mock_hass, mock_account_dict, mock_get_automations, mock_add_devices
):
    """Buttons that failed to add are added again on the next setup."""
    mock_add_devices.return_value = False

    assert not await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    assert mock_account_dict["entities"]["button"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        {"return_value": None},
        {"side_effect": AlexapyConnectionError},
        {"side_effect": AlexapyLoginError},
        {"side_effect": AlexapyTooManyRequestsError},
        {"side_effect": ClientError},
        {"side_effect": _hang},
    ],
)
async def test_setup_keeps_restart_buttons_when_routines_cannot_be_fetched(
    mock_hass,
    mock_account_dict,
    mock_get_automations,
    mock_add_devices,
    mock_relogin,
    failure,
):
    """A failed routine fetch still adds the restart buttons."""
    mock_get_automations.configure_mock(**failure)
    mock_account_dict["devices"]["media_player"] = {
        "ECHO": {"deviceType": "TYPE", "capabilities": ["ALEXA_DEVICE_REBOOT"]}
    }
    mock_account_dict["entities"]["media_player"] = {
        "ECHO": MagicMock(unique_id="ECHO")
    }

    with patch(f"{BUTTON}.ROUTINES_TIMEOUT", 0.01):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    assert list(mock_account_dict["entities"]["button"]) == ["ECHO"]
    relogin = call(mock_hass, mock_account_dict["login_obj"], EMAIL)
    login_failed = failure == {"side_effect": AlexapyLoginError}
    assert mock_relogin.call_args_list == ([relogin] if login_failed else [])


@pytest.mark.asyncio
async def test_press_runs_routine_on_available_echo(
    mock_account_dict, button, mock_get_automations
):
    """The routine runs from the first available Echo that isn't a group."""
    offline = _client(available=False)
    group = _client(device_family="WHA")
    echo = _client()
    mock_account_dict["entities"]["media_player"] = {
        "OFFLINE": offline,
        "GROUP": group,
        "ECHO": echo,
    }

    await button.async_press()

    echo.check_login_changes.assert_called_once()
    echo.alexa_api.run_routine.assert_awaited_once_with("Good morning", queue_delay=3.0)
    offline.alexa_api.run_routine.assert_not_awaited()
    group.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("attributes", [{"hass": None}, {"enabled": False}])
async def test_press_skips_unusable_echo(
    mock_account_dict, button, echo, mock_get_automations, attributes
):
    """An Echo that wasn't added or has been disabled is not used."""
    unusable = _client(**attributes)
    mock_account_dict["entities"]["media_player"]["UNUSABLE"] = unusable
    mock_account_dict["last_called"] = {"serialNumber": "UNUSABLE"}

    await button.async_press()

    echo.alexa_api.run_routine.assert_awaited_once()
    unusable.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
async def test_press_without_available_echo_raises(
    mock_account_dict, button, mock_get_automations
):
    """Pressing with no Echo to run the routine from is an error."""
    mock_account_dict["entities"]["media_player"] = {
        "OFFLINE": _client(available=False)
    }

    with pytest.raises(HomeAssistantError, match="No Echo"):
        await button.async_press()


@pytest.mark.asyncio
async def test_press_uses_current_routine_name(
    button, echo, automations, mock_get_automations
):
    """A routine renamed in the Alexa app still runs."""
    automations[0]["name"] = "Morning"

    await button.async_press()

    echo.alexa_api.run_routine.assert_awaited_once_with("Morning", queue_delay=3.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("automation_id", ["amzn1.alexa.automation.2", "deleted"])
async def test_press_disabled_or_deleted_routine_raises(
    mock_account_dict, echo, mock_get_automations, automation_id
):
    """Pressing the button of a routine that can't run is an error."""
    button = AlexaRoutineButton(
        mock_account_dict, mock_account_dict["config_entry"], automation_id, "Old"
    )

    with pytest.raises(HomeAssistantError, match="not an enabled"):
        await button.async_press()

    echo.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
async def test_press_prefers_last_called_echo(
    mock_account_dict, button, echo, mock_get_automations
):
    """The routine runs from the Echo last spoken to."""
    last = _client()
    mock_account_dict["entities"]["media_player"]["LAST"] = last
    mock_account_dict["last_called"] = {"serialNumber": "LAST"}

    await button.async_press()

    last.alexa_api.run_routine.assert_awaited_once()
    echo.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("other", SHADOWING_ROUTINES)
async def test_press_routine_shadowed_by_earlier_match_raises(
    button, echo, automations, mock_get_automations, other
):
    """A routine alexapy would mistake for this one by name or phrase is an error."""
    automations.insert(0, dict(other, status="ENABLED"))

    with pytest.raises(HomeAssistantError, match="Another Alexa routine"):
        await button.async_press()

    echo.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
async def test_press_routine_ahead_of_same_name_runs(
    button, echo, automations, mock_get_automations
):
    """A routine that alexapy finds first by its name still runs."""
    automations.append(
        {
            "automationId": "amzn1.alexa.automation.4",
            "name": "Good morning",
            "status": "ENABLED",
        }
    )

    await button.async_press()

    echo.alexa_api.run_routine.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        {"return_value": None},
        {"side_effect": AlexapyConnectionError},
        {"side_effect": AlexapyTooManyRequestsError},
        {"side_effect": ClientError},
        {"side_effect": _hang},
    ],
)
async def test_press_when_routines_cannot_be_fetched_raises(
    button, echo, mock_get_automations, failure
):
    """A failed routine fetch on press is an error."""
    mock_get_automations.configure_mock(**failure)

    with (
        patch(f"{BUTTON}.ROUTINES_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="Unable to"),
    ):
        await button.async_press()

    echo.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AlexapyConnectionError,
        AlexapyLoginError,
        AlexapyTooManyRequestsError,
        ClientError,
        TimeoutError,
    ],
)
async def test_press_when_routine_fails_to_run_raises(
    button, echo, mock_get_automations, mock_relogin, error
):
    """An error while running the routine is reported."""
    echo.alexa_api.run_routine.side_effect = error

    with pytest.raises(HomeAssistantError, match="Unable to run Good morning"):
        await button.async_press()

    relogin = call(button.hass, echo._login, echo._login.email)
    assert mock_relogin.call_args_list == (
        [relogin] if error is AlexapyLoginError else []
    )


@pytest.mark.asyncio
async def test_press_cancelled_during_send_still_runs_routine(
    button, echo, mock_get_automations
):
    """Cancelling a press doesn't cancel a routine being sent."""
    sending, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _send(*_args, **_kwargs):
        sending.set()
        await release.wait()
        sent.set()

    echo.alexa_api.run_routine.side_effect = _send
    press = asyncio.create_task(button.async_press())
    async with asyncio.timeout(1):
        await sending.wait()
        press.cancel()
        with pytest.raises(asyncio.CancelledError):
            await press
        release.set()
        await sent.wait()
