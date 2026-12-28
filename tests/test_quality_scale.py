"""Regression tests for integration quality-scale baseline fixes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest
from runtime_test_helpers import install_account, remove_account

from custom_components.alexa_media import async_setup, async_unload_entry
from custom_components.alexa_media.config_flow import OptionsFlowHandler
from custom_components.alexa_media.const import (
    CONF_DEBUG,
    DATA_ALEXAMEDIA,
    DEFAULT_DEBUG,
)
from custom_components.alexa_media.helpers import config_entry_option
from custom_components.alexa_media.services import AlexaMediaServices

EMAIL = "test@example.com"  # noqa: S105


def test_config_entry_option_prefers_options():
    """Options win over legacy values still stored in data."""
    entry = MagicMock()
    entry.options = {CONF_DEBUG: True}
    entry.data = {CONF_DEBUG: False}

    assert config_entry_option(entry, CONF_DEBUG, DEFAULT_DEBUG) is True


def test_config_entry_option_falls_back_to_data():
    """Entries created before the options split keep working."""
    entry = MagicMock()
    entry.options = {}
    entry.data = {CONF_DEBUG: True}

    assert config_entry_option(entry, CONF_DEBUG, DEFAULT_DEBUG) is True


@pytest.mark.asyncio
async def test_options_flow_writes_options_only():
    """The options flow must not overwrite ConfigEntry.data."""
    entry = MagicMock()
    entry.data = {"email": EMAIL}
    entry.options = {}
    entry.entry_id = "entry-id"

    handler = OptionsFlowHandler(entry)
    handler.hass = MagicMock()
    handler.handler = entry.entry_id
    handler.hass.config_entries.async_get_known_entry.return_value = entry
    handler._config_entry = entry
    handler.async_create_entry = MagicMock(return_value={"type": "create_entry"})

    user_input = {
        "public_url": "https://example.com",
        "include_devices": " Kitchen ",
        "exclude_devices": " Garage ",
        "scan_interval": 60,
        "queue_delay": 1.5,
        "extended_entity_discovery": True,
        "debug": False,
    }

    result = await handler.async_step_init(user_input)

    handler.hass.config_entries.async_update_entry.assert_not_called()
    handler.async_create_entry.assert_called_once_with(
        title="",
        data={
            "public_url": "https://example.com/",
            "include_devices": "Kitchen",
            "exclude_devices": "Garage",
            "scan_interval": 60,
            "queue_delay": 1.5,
            "extended_entity_discovery": True,
            "debug": False,
        },
    )
    assert result == {"type": "create_entry"}


@pytest.mark.asyncio
async def test_options_flow_keeps_empty_public_url():
    """An empty public URL must stay empty, not become a root URL."""
    entry = MagicMock()
    entry.data = {"email": EMAIL}
    entry.options = {}
    entry.entry_id = "entry-id"

    handler = OptionsFlowHandler(entry)
    handler.hass = MagicMock()
    handler.handler = entry.entry_id
    handler.hass.config_entries.async_get_known_entry.return_value = entry
    handler._config_entry = entry
    handler.async_create_entry = MagicMock(return_value={"type": "create_entry"})

    user_input = {
        "public_url": "",
        "include_devices": "",
        "exclude_devices": "",
        "scan_interval": 60,
        "queue_delay": 1.5,
        "extended_entity_discovery": False,
        "debug": False,
    }

    await handler.async_step_init(user_input)

    assert handler.async_create_entry.call_args.kwargs["data"]["public_url"] == ""


@pytest.mark.asyncio
async def test_async_setup_registers_services_once():
    """Services are registered from async_setup, not per config entry."""
    hass = MagicMock()
    hass.data = {}
    metrics = MagicMock()
    services = MagicMock()
    services.register = AsyncMock()

    with (
        patch(
            "custom_components.alexa_media.AlexaMetrics", return_value=metrics
        ) as metrics_cls,
        patch(
            "custom_components.alexa_media.async_get_integration",
            new_callable=AsyncMock,
            return_value=MagicMock(name="Alexa Media Player", version="5.19.0"),
        ),
        patch(
            "custom_components.alexa_media.AlexaMediaServices",
            return_value=services,
        ) as services_cls,
    ):
        assert await async_setup(hass, {})
        assert await async_setup(hass, {})

    metrics_cls.assert_called_with(hass)
    services_cls.assert_called_once()
    callbacks = services_cls.call_args.kwargs["functions"]
    login = MagicMock(email=EMAIL)
    with patch(
        "custom_components.alexa_media._async_update_last_called_global",
        new_callable=AsyncMock,
    ) as refresh:
        await callbacks["update_last_called"](login)
    refresh.assert_awaited_once_with(hass, login, EMAIL, direct=True)

    schedule = MagicMock()
    other_schedule = MagicMock()
    install_account(hass, EMAIL, {"schedule_notifications_refresh": schedule})
    install_account(
        hass,
        "other@example.com",
        {"schedule_notifications_refresh": other_schedule},
    )
    callbacks["schedule_notifications_refresh"](
        hass, EMAIL, device_serial="serial", reason="create_alarm"
    )
    schedule.assert_called_once_with(
        hass, EMAIL, device_serial="serial", reason="create_alarm"
    )
    callbacks["schedule_notifications_refresh"](
        hass,
        EMAIL,
        device_serial="serial",
        reason="disable_alarm",
        notification_index="alarm",
    )
    schedule.assert_called_with(
        hass,
        EMAIL,
        device_serial="serial",
        reason="disable_alarm",
        notification_index="alarm",
    )
    other_schedule.assert_not_called()
    callbacks["schedule_notifications_refresh"](hass, "unloaded@example.com")
    # The persistent service must look up the current account after reload.
    replacement = MagicMock()
    install_account(hass, EMAIL, {"schedule_notifications_refresh": replacement})
    callbacks["schedule_notifications_refresh"](hass, EMAIL)
    replacement.assert_called_once_with(hass, EMAIL, device_serial=None, reason="")
    assert schedule.call_count == 2
    remove_account(hass, EMAIL)
    callbacks["schedule_notifications_refresh"](hass, EMAIL)
    assert replacement.call_count == 1
    services.register.assert_awaited_once()
    assert hass.data[DATA_ALEXAMEDIA]["services"] is services


@pytest.mark.asyncio
async def test_force_logout_without_accounts_raises_service_error():
    """Registered services explain when no account has a login object."""
    hass = MagicMock()
    install_account(hass, EMAIL, {})
    services = AlexaMediaServices(hass)
    call = MagicMock()
    call.data = {}

    with pytest.raises(ServiceValidationError):
        await services.force_logout(call)


@pytest.mark.asyncio
async def test_force_logout_rejects_requested_unknown_account():
    """A request naming an unknown account is rejected before any change."""
    hass = MagicMock()
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": MagicMock(email=EMAIL),
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
            "relogin_unsubs": (MagicMock(),),
        },
    )
    services = AlexaMediaServices(hass)
    call = MagicMock()
    call.data = {"email": ["other@example.com"]}

    with pytest.raises(ServiceValidationError):
        await services.force_logout(call)


@pytest.mark.asyncio
async def test_last_called_reports_requested_account_not_loaded():
    """An explicit email that is not loaded is reported, not silently skipped."""
    hass = MagicMock()
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": MagicMock(email=EMAIL),
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
        },
    )
    services = AlexaMediaServices(hass, functions={"update_last_called": AsyncMock()})
    call = MagicMock()
    call.data = {"email": ["other@example.com"]}

    with pytest.raises(ServiceValidationError):
        await services.last_call_handler(call)


@pytest.mark.asyncio
async def test_update_last_called_service_uses_registered_callback():
    """The service calls the injected update_last_called implementation."""
    login = MagicMock(email=EMAIL)
    callback = AsyncMock()
    hass = MagicMock()
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
            "service_update_last_called_task": None,
        },
    )
    hass.async_create_task.side_effect = asyncio.create_task
    services = AlexaMediaServices(hass, functions={"update_last_called": callback})
    call = MagicMock()
    call.data = {"email": [EMAIL]}

    await services.last_call_handler(call)
    callback.assert_awaited_once_with(login)


@pytest.mark.asyncio
async def test_overlapping_last_called_requests_share_work_after_caller_cancellation():
    """Each caller waits, and cancelling one caller preserves the shared task."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def refresh(_login):
        started.set()
        await release.wait()

    callback = AsyncMock(side_effect=refresh)
    login = MagicMock(email=EMAIL)
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": login})
    hass.async_create_task.side_effect = asyncio.create_task
    services = AlexaMediaServices(hass, functions={"update_last_called": callback})
    call = MagicMock(data={"email": [EMAIL]})

    first = asyncio.create_task(services.last_call_handler(call))
    await started.wait()
    second = asyncio.create_task(services.last_call_handler(call))
    await asyncio.sleep(0)
    try:
        assert not first.done()
        assert not second.done()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not account["service_update_last_called_task"].done()
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)

    callback.assert_awaited_once_with(login)
    assert "service_update_last_called_task" not in account


@pytest.mark.asyncio
async def test_unloading_one_last_called_account_keeps_waiting_for_the_other():
    """Unload can cancel its own refresh while the action awaits other accounts."""
    email_other = "other@example.com"
    started = {email: asyncio.Event() for email in (EMAIL, email_other)}
    release = asyncio.Event()

    async def refresh(login):
        started[login.email].set()
        await release.wait()

    hass = MagicMock()
    first = install_account(hass, EMAIL, {"login_obj": MagicMock(email=EMAIL)})
    install_account(hass, email_other, {"login_obj": MagicMock(email=email_other)})
    hass.async_create_task.side_effect = asyncio.create_task
    services = AlexaMediaServices(hass, functions={"update_last_called": refresh})
    task = asyncio.create_task(services.last_call_handler(MagicMock(data={})))
    await asyncio.gather(*(event.wait() for event in started.values()))
    try:
        refresh_task = first["service_update_last_called_task"]
        refresh_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh_task
        assert not task.done()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_services_survive_unloading_last_account():
    """Unloading accounts cancels work but keeps the one-time domain services."""
    hass = MagicMock()
    services = AlexaMediaServices(hass, functions={"update_last_called": AsyncMock()})
    other_email = "other@example.com"
    install_account(hass, EMAIL, {"login_obj": MagicMock()})
    install_account(hass, other_email, {"login_obj": MagicMock()})
    first, second = hass._runtime_test_entries
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": services,
            "metrics": MagicMock(),
            "notify_service": MagicMock(),
        }
    }
    await services.register()
    registrations = hass.services.async_register.call_count
    # The accounts must be eligible before unload, otherwise the error checks
    # below could pass for the wrong reason.
    assert {account.email for account in services._get_accounts().values()} == {
        EMAIL,
        other_email,
    }
    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, first)
        first.state = ConfigEntryState.NOT_LOADED
        assert second.runtime_data is not None
        assert await async_unload_entry(hass, second)
        second.state = ConfigEntryState.NOT_LOADED
    assert hass.data[DATA_ALEXAMEDIA]["services"] is services
    assert "metrics" not in hass.data[DATA_ALEXAMEDIA]
    assert "notify_service" not in hass.data[DATA_ALEXAMEDIA]
    assert hass.services.async_register.call_count == registrations
    hass.services.async_remove.assert_not_called()
    with pytest.raises(ServiceValidationError):
        await services.last_call_handler(MagicMock(data={}))
    with pytest.raises(ServiceValidationError):
        await services.repeat_last_message(
            MagicMock(data={"entity_id": ["media_player.kitchen"]}, context=Context())
        )


@pytest.mark.asyncio
async def test_unload_keeps_config_flows_for_another_account():
    """A reauth flow can still start while another entry stays loaded."""
    hass = MagicMock()
    install_account(hass, EMAIL, {"login_obj": MagicMock()})
    install_account(hass, "other@example.com", {"login_obj": MagicMock()})
    first, second = hass._runtime_test_entries
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": MagicMock(),
            "config_flows": {},
        }
    }
    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, first)
        first.state = ConfigEntryState.NOT_LOADED

    assert "config_flows" in hass.data[DATA_ALEXAMEDIA]
    assert first.runtime_data is not None
    assert second.runtime_data is not None


@pytest.mark.asyncio
async def test_unload_aborts_only_reauth_flows_owned_by_the_entry():
    """A same-email sibling keeps its reauth flow when one entry unloads."""
    hass = MagicMock()
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.com")
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.co.uk")
    first, second = hass._runtime_test_entries
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": MagicMock(),
            "config_flows": {
                # The entry owns this flow even though the key is stale, for
                # example after a domain-mismatch reauth changed CONF_URL.
                f"{EMAIL} - amazon.com.br": {
                    "flow_id": "us-flow",
                    "context": {"entry_id": first.entry_id},
                },
                f"{EMAIL} - amazon.co.uk": {
                    "flow_id": "uk-flow",
                    "context": {"entry_id": second.entry_id},
                },
            },
        }
    }

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, first)

    hass.config_entries.flow.async_abort.assert_called_once_with("us-flow")
    flows = hass.data[DATA_ALEXAMEDIA]["config_flows"]
    assert f"{EMAIL} - amazon.com.br" not in flows
    assert f"{EMAIL} - amazon.co.uk" in flows


@pytest.mark.asyncio
async def test_unload_aborts_a_legacy_flow_only_for_its_marketplace_key():
    """A stored flow without an owner entry matches its exact marketplace key."""
    hass = MagicMock()
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.com")
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.co.uk")
    first, _second = hass._runtime_test_entries
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": MagicMock(),
            "config_flows": {
                f"{EMAIL} - amazon.com": {"flow_id": "us-flow"},
                f"{EMAIL} - amazon.co.uk": {"flow_id": "uk-flow"},
            },
        }
    }

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, first)

    hass.config_entries.flow.async_abort.assert_called_once_with("us-flow")
    flows = hass.data[DATA_ALEXAMEDIA]["config_flows"]
    assert f"{EMAIL} - amazon.com" not in flows
    assert f"{EMAIL} - amazon.co.uk" in flows


@pytest.mark.asyncio
async def test_unload_prunes_a_completed_flow_placeholder_for_its_marketplace():
    """A completed reauth placeholder is dropped only for the unloading entry."""
    hass = MagicMock()
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.com")
    install_account(hass, EMAIL, {"login_obj": MagicMock()}, url="amazon.co.uk")
    first, _second = hass._runtime_test_entries
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": MagicMock(),
            "config_flows": {
                f"{EMAIL} - amazon.com": None,
                f"{EMAIL} - amazon.co.uk": None,
            },
        }
    }

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, first)

    hass.config_entries.flow.async_abort.assert_not_called()
    flows = hass.data[DATA_ALEXAMEDIA]["config_flows"]
    assert f"{EMAIL} - amazon.com" not in flows
    assert f"{EMAIL} - amazon.co.uk" in flows
