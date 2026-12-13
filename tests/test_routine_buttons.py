"""Tests for the Alexa routine buttons."""

import asyncio
import json
from types import SimpleNamespace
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
MORNING_NODE = {
    "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
    "type": "Alexa.Speak",
    "operationPayload": {"textToSpeak": "Good morning"},
}
OTHER_NODE = {
    "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
    "type": "Alexa.Speak",
    "operationPayload": {"textToSpeak": "Other routine"},
}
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
    client.alexa_api.run_behavior = AsyncMock()
    client.alexa_api.run_routine = AsyncMock()
    return client


def _sequence(*nodes):
    """Return a routine sequence running nodes."""
    return {
        "@type": "com.amazon.alexa.behaviors.model.Sequence",
        "startNode": {
            "@type": "com.amazon.alexa.behaviors.model.SerialNode",
            "nodesToExecute": list(nodes),
        },
    }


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
            "sequence": _sequence(MORNING_NODE),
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
        f"{BUTTON}.async_get_routines",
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
    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
    offline.alexa_api.run_behavior.assert_not_awaited()
    group.alexa_api.run_behavior.assert_not_awaited()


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

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
    unusable.alexa_api.run_behavior.assert_not_awaited()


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

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )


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

    echo.alexa_api.run_behavior.assert_not_awaited()


@pytest.mark.asyncio
async def test_press_prefers_last_called_echo(
    mock_account_dict, button, echo, mock_get_automations
):
    """The routine runs from the Echo last spoken to."""
    last = _client()
    mock_account_dict["entities"]["media_player"]["LAST"] = last
    mock_account_dict["last_called"] = {"serialNumber": "LAST"}

    await button.async_press()

    last.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
    echo.alexa_api.run_behavior.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("other", SHADOWING_ROUTINES)
async def test_press_runs_this_routine_when_another_matches_its_name(
    button, echo, automations, mock_get_automations, other
):
    """A routine alexapy would find first by name or phrase is not run instead."""
    automations.insert(0, dict(other, status="ENABLED", sequence=_sequence(OTHER_NODE)))

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
    echo.alexa_api.run_routine.assert_not_awaited()


@pytest.mark.asyncio
async def test_press_runs_validated_routine_when_routines_change(
    button, echo, automations, mock_get_automations
):
    """Renaming routines after the press is validated can't swap the routine run."""
    renamed = [
        dict(automations[0], name="New"),
        {
            "automationId": "amzn1.alexa.automation.4",
            "name": "Good morning",
            "status": "ENABLED",
            "sequence": _sequence(OTHER_NODE),
        },
    ]
    mock_get_automations.side_effect = [automations, renamed]

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
    echo.alexa_api.run_routine.assert_not_awaited()
    assert mock_get_automations.await_count == 1


@pytest.mark.asyncio
async def test_press_fills_in_current_device(
    button, echo, automations, mock_get_automations
):
    """Routine actions on the current device run on the pressing Echo."""
    echo._device_type = "A3S5BH2HU6VAYF"
    echo.device_serial_number = "G090XXXX"
    echo._locale = None
    node = {
        "type": "Alexa.Speak",
        "operationPayload": {
            "deviceType": "ALEXA_CURRENT_DEVICE_TYPE",
            "deviceSerialNumber": "ALEXA_CURRENT_DSN",
            "locale": "ALEXA_CURRENT_LOCALE",
            "customerId": "ALEXA_CUSTOMER_ID",
            "targets": [{"deviceSerialNumber": "ALEXA_CURRENT_DSN"}],
        },
    }
    other_device = {
        "type": "Alexa.Speak",
        "operationPayload": {
            "deviceType": "A1RABVCI4QCIKC",
            "deviceSerialNumber": "OTHER",
            "locale": "de-DE",
        },
    }
    automations[0]["sequence"] = _sequence(node, other_device)

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [
            {
                "type": "Alexa.Speak",
                "operationPayload": {
                    "deviceType": "A3S5BH2HU6VAYF",
                    "deviceSerialNumber": "G090XXXX",
                    "locale": "en-US",
                    "customerId": "ALEXA_CUSTOMER_ID",
                    "targets": [{"deviceSerialNumber": "G090XXXX"}],
                },
            },
            other_device,
        ],
        queue_delay=3.0,
    )


@pytest.mark.asyncio
async def test_press_uses_current_device_locale(
    button, echo, automations, mock_get_automations
):
    """The current locale placeholder uses the pressing Echo's locale."""
    echo._locale = "de-DE"
    node = {
        "type": "Alexa.Speak",
        "operationPayload": {"locale": "ALEXA_CURRENT_LOCALE"},
    }
    automations[0]["sequence"] = _sequence(node)

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [{"type": "Alexa.Speak", "operationPayload": {"locale": "de-DE"}}],
        queue_delay=3.0,
    )


@pytest.mark.asyncio
async def test_press_runs_start_node_without_node_list(
    button, echo, automations, mock_get_automations
):
    """A routine whose start node is a single action runs that action."""
    automations[0]["sequence"] = {"startNode": MORNING_NODE}

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(MORNING_NODE, queue_delay=3.0)


@pytest.mark.asyncio
async def test_press_uses_default_queue_delay(
    mock_account_dict, button, echo, mock_get_automations
):
    """Without a queue delay option the default delay is used."""
    mock_account_dict["options"] = {}

    await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=1.5
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sequence",
    [
        None,
        {},
        {"startNode": None},
        {"startNode": "node"},
        {"startNode": {}},
        _sequence(),
        {"startNode": {"nodesToExecute": "invalid"}},
        {"startNode": {"nodesToExecute": None}},
        "sequence",
    ],
)
async def test_press_routine_without_actions_raises(
    button, echo, automations, mock_get_automations, sequence
):
    """A routine without a sequence to run is an error."""
    automations[0]["sequence"] = sequence

    with pytest.raises(HomeAssistantError, match="has no actions"):
        await button.async_press()

    echo.alexa_api.run_behavior.assert_not_awaited()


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

    echo.alexa_api.run_behavior.assert_not_awaited()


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
    echo.alexa_api.run_behavior.side_effect = error

    with pytest.raises(HomeAssistantError, match="Unable to run Good morning"):
        await button.async_press()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )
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

    echo.alexa_api.run_behavior.side_effect = _send
    press = asyncio.create_task(button.async_press())
    async with asyncio.timeout(1):
        await sending.wait()
        press.cancel()
        with pytest.raises(asyncio.CancelledError):
            await press
        release.set()
        await sent.wait()

    echo.alexa_api.run_behavior.assert_awaited_once_with(
        [MORNING_NODE], queue_delay=3.0
    )


def _routine_response(body, status=200):
    """Return a response for the real routine discovery helper."""
    return SimpleNamespace(status=status, text=AsyncMock(return_value=body))


@pytest.mark.asyncio
async def test_confirmed_empty_discovery_keeps_available_restart_button(
    mock_hass, mock_account_dict, echo, mock_add_devices, caplog
):
    """An independently confirmed empty account does not warn or lose its Echo."""
    mock_account_dict["login_obj"].url = "amazon.de"
    mock_account_dict["devices"]["media_player"]["ECHO"] = {
        "deviceType": "TYPE",
        "capabilities": ["ALEXA_DEVICE_REBOOT"],
    }
    confirmation = {"data": {"automations": {"items": [], "nextToken": None}}}
    with patch(
        "custom_components.alexa_media.routines_empty.AlexaAPI._static_request",
        new_callable=AsyncMock,
        side_effect=[
            _routine_response(""),
            _routine_response(json.dumps(confirmation)),
        ],
    ) as request:
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    buttons = mock_account_dict["entities"]["button"]
    assert list(buttons) == ["ECHO"]
    assert buttons["ECHO"].available is True
    assert request.await_count == 2
    assert "Unable to fetch Alexa routines" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("confirming", [False, True])
async def test_real_discovery_auth_failure_reports_relogin(
    mock_hass, mock_account_dict, echo, mock_add_devices, mock_relogin, confirming
):
    """Authentication failures in either request still reach the setup handler."""
    mock_account_dict["login_obj"].url = "amazon.de"
    mock_account_dict["devices"]["media_player"]["ECHO"] = {
        "deviceType": "TYPE",
        "capabilities": ["ALEXA_DEVICE_REBOOT"],
    }
    responses = (
        [_routine_response(""), AlexapyLoginError()]
        if confirming
        else AlexapyLoginError()
    )
    with patch(
        "custom_components.alexa_media.routines_empty.AlexaAPI._static_request",
        new_callable=AsyncMock,
        side_effect=responses,
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    mock_relogin.assert_called_once_with(
        mock_hass, mock_account_dict["login_obj"], EMAIL
    )
    assert mock_account_dict["entities"]["button"]["ECHO"].available is True


@pytest.mark.asyncio
@pytest.mark.parametrize("confirming", [False, True])
async def test_real_discovery_timeout_keeps_restart_button(
    mock_hass, mock_account_dict, echo, mock_add_devices, confirming
):
    """The caller's deadline bounds REST and GraphQL without losing the Echo."""
    mock_account_dict["login_obj"].url = "amazon.de"
    mock_account_dict["devices"]["media_player"]["ECHO"] = {
        "deviceType": "TYPE",
        "capabilities": ["ALEXA_DEVICE_REBOOT"],
    }
    calls = 0

    async def hang(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if confirming and calls == 1:
            return _routine_response("")
        await asyncio.Event().wait()

    with (
        patch(
            "custom_components.alexa_media.routines_empty.AlexaAPI._static_request",
            side_effect=hang,
        ),
        patch(f"{BUTTON}.ROUTINES_TIMEOUT", 0.01),
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    assert calls == (2 if confirming else 1)
    assert mock_account_dict["entities"]["button"]["ECHO"].available is True


@pytest.mark.asyncio
async def test_real_discovery_recovers_without_losing_existing_buttons(
    mock_hass, mock_account_dict, echo, mock_add_devices, automations
):
    """Transient discovery failures preserve existing entities and later recover."""
    mock_account_dict["login_obj"].url = "amazon.de"
    mock_account_dict["devices"]["media_player"]["ECHO"] = {
        "deviceType": "TYPE",
        "capabilities": ["ALEXA_DEVICE_REBOOT"],
    }
    with patch(
        "custom_components.alexa_media.routines_empty.AlexaAPI._static_request",
        new_callable=AsyncMock,
        side_effect=[
            _routine_response("", 503),
            _routine_response(json.dumps(automations)),
            _routine_response("", 429),
        ],
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        restart = mock_account_dict["entities"]["button"]["ECHO"]
        assert restart.available is True
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        routine = mock_account_dict["entities"]["button"]["amzn1.alexa.automation.1"]
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    buttons = mock_account_dict["entities"]["button"]
    assert buttons["ECHO"] is restart
    assert restart.available is True
    assert buttons["amzn1.alexa.automation.1"] is routine
    assert mock_add_devices.call_args_list[-1].args[1] == []
