"""Edge-case tests for display recovery helpers and to-do coordinator."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_EMAIL
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.display import (
    _report_display_relogin,
    display_registration_is_current,
)
from custom_components.alexa_media.todo import AlexaListsCoordinator

EMAIL = "test@example.com"  # noqa: S105


def test_display_registration_requires_owning_entry():
    """A missing or foreign config entry cannot keep a registration alive."""
    hass = MagicMock()

    assert not display_registration_is_current(hass, EMAIL, {})
    assert not display_registration_is_current(
        hass,
        EMAIL,
        {"config_entry": SimpleNamespace(runtime_data=object())},
    )

    account = {}
    entry = SimpleNamespace(runtime_data=account)
    account["config_entry"] = entry
    hass.config_entries.async_entries.return_value = [entry]
    assert display_registration_is_current(hass, EMAIL, account) is True

    hass.config_entries.async_entries.return_value = []
    assert display_registration_is_current(hass, EMAIL, account) is False


def test_report_display_relogin_skips_missing_or_already_marked_account():
    """No report is sent when the account is gone or already marked."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")

    with (
        patch(
            "custom_components.alexa_media.display.get_account_or_none",
            return_value=None,
        ) as get_account,
        patch(
            "custom_components.alexa_media.display.report_relogin_required"
        ) as report,
    ):
        _report_display_relogin(hass, login)
    get_account.assert_called_once_with(hass, EMAIL, "amazon.com")
    report.assert_not_called()

    account = {"display_relogin_reported": True}
    with (
        patch(
            "custom_components.alexa_media.display.get_account_or_none",
            return_value=account,
        ),
        patch(
            "custom_components.alexa_media.display.report_relogin_required"
        ) as report,
    ):
        _report_display_relogin(hass, login)
    report.assert_not_called()


def test_todo_coordinator_login_wraps_missing_account_key_error(hass):
    """A missing account lookup is reported as an unavailable account."""
    config_entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    config_entry.add_to_hass(hass)
    coordinator = AlexaListsCoordinator(hass, config_entry)

    with pytest.raises(
        HomeAssistantError, match="The Alexa account is not loaded"
    ) as exc:
        _ = coordinator.login

    assert isinstance(exc.value.__cause__, KeyError)


async def test_todo_refresh_list_ignores_missing_list(hass):
    """Refreshing a list that is not in the snapshot is a no-op."""
    config_entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    config_entry.add_to_hass(hass)
    coordinator = AlexaListsCoordinator(hass, config_entry)
    listener = MagicMock()
    unsub = coordinator.async_add_listener(listener)
    try:
        with patch.object(coordinator, "_read_items", AsyncMock()) as read:
            coordinator.data = None
            await coordinator.async_refresh_list("missing")
            assert coordinator.data is None

            coordinator.data = {"other": object()}
            await coordinator.async_refresh_list("missing")

        read.assert_not_awaited()
        listener.assert_not_called()
    finally:
        unsub()
        await coordinator.async_shutdown()
