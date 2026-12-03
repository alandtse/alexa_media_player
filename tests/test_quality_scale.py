"""Regression tests for integration quality-scale baseline fixes."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.alexa_media import (
    _async_update_last_called_global,
    async_setup,
    async_unload_entry,
)
from custom_components.alexa_media.config_flow import OptionsFlowHandler
from custom_components.alexa_media.const import (
    CONF_DEBUG,
    DATA_ALEXAMEDIA,
    DEFAULT_DEBUG,
    LAST_CALLED_429_BACKOFF_MAX_S,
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
    refresh.assert_awaited_once_with(hass, login, EMAIL, force=True)
    schedule = MagicMock()
    other_schedule = MagicMock()
    hass.data[DATA_ALEXAMEDIA]["accounts"] = {
        EMAIL: {"schedule_notifications_refresh": schedule},
        "other@example.com": {"schedule_notifications_refresh": other_schedule},
    }
    callbacks["schedule_notifications_refresh"](
        hass, EMAIL, device_serial="serial", reason="create_alarm"
    )
    schedule.assert_called_once_with(
        hass, EMAIL, device_serial="serial", reason="create_alarm"
    )
    other_schedule.assert_not_called()
    callbacks["schedule_notifications_refresh"](hass, "unloaded@example.com")
    # The persistent service must look up the current account after reload.
    replacement = MagicMock()
    hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL] = {
        "schedule_notifications_refresh": replacement
    }
    callbacks["schedule_notifications_refresh"](hass, EMAIL)
    replacement.assert_called_once_with(hass, EMAIL, device_serial=None, reason="")
    assert schedule.call_count == 1
    del hass.data[DATA_ALEXAMEDIA]["accounts"]
    callbacks["schedule_notifications_refresh"](hass, EMAIL)
    assert replacement.call_count == 1
    services.register.assert_awaited_once()
    assert hass.data[DATA_ALEXAMEDIA]["services"] is services


@pytest.mark.asyncio
async def test_force_logout_without_accounts_raises_service_error():
    """Registered services explain when no account has a login object."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {"accounts": {EMAIL: {}}}}
    services = AlexaMediaServices(hass)
    call = MagicMock()
    call.data = {}

    with pytest.raises(ServiceValidationError):
        await services.force_logout(call)


@pytest.mark.asyncio
async def test_force_logout_rejects_requested_unknown_account():
    """A request naming an unknown account is rejected before any change."""
    hass = MagicMock()
    hass.data = {
        DATA_ALEXAMEDIA: {
            "accounts": {
                EMAIL: {
                    "login_obj": MagicMock(email=EMAIL),
                    "config_entry": MagicMock(state=ConfigEntryState.LOADED),
                    "relogin_unsubs": (MagicMock(),),
                }
            }
        }
    }
    services = AlexaMediaServices(hass)
    call = MagicMock()
    call.data = {"email": ["other@example.com"]}

    with pytest.raises(ServiceValidationError):
        await services.force_logout(call)


@pytest.mark.asyncio
async def test_last_called_reports_requested_account_not_loaded():
    """An explicit email that is not loaded is reported, not silently skipped."""
    hass = MagicMock()
    hass.data = {
        DATA_ALEXAMEDIA: {
            "accounts": {
                EMAIL: {
                    "login_obj": MagicMock(email=EMAIL),
                    "config_entry": MagicMock(state=ConfigEntryState.LOADED),
                }
            }
        }
    }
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
    hass.data = {
        DATA_ALEXAMEDIA: {
            "accounts": {
                EMAIL: {
                    "login_obj": login,
                    "config_entry": MagicMock(state=ConfigEntryState.LOADED),
                    "service_update_last_called_task": None,
                }
            }
        }
    }
    hass.async_create_task.side_effect = lambda coro, **kwargs: asyncio.create_task(
        coro
    )
    services = AlexaMediaServices(hass, functions={"update_last_called": callback})
    call = MagicMock()
    call.data = {"email": [EMAIL]}

    await services.last_call_handler(call)

    callback.assert_awaited_once_with(login)
    assert (
        "service_update_last_called_task"
        not in hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
    )


@pytest.mark.asyncio
async def test_cancelled_last_called_task_preserves_replacement():
    """A cancelled request cannot hide the task that unload still needs to cancel."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def callback(login):
        started.set()
        await release.wait()

    def account():
        return {
            "login_obj": MagicMock(email=EMAIL),
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
        }

    hass = MagicMock()
    accounts = {EMAIL: account()}
    hass.data = {DATA_ALEXAMEDIA: {"accounts": accounts}}
    hass.async_create_task.side_effect = lambda coro, **kwargs: asyncio.create_task(
        coro
    )
    services = AlexaMediaServices(hass, functions={"update_last_called": callback})
    call = MagicMock(data={"email": [EMAIL]})
    old_call = asyncio.create_task(services.last_call_handler(call))
    await started.wait()
    old = accounts[EMAIL]["service_update_last_called_task"]
    # Queue the new caller before cancellation lets the old worker clean up.
    new_call = asyncio.create_task(services.last_call_handler(call))
    accounts[EMAIL] = account()
    old.cancel()
    try:
        await old_call
        assert accounts[EMAIL]["service_update_last_called_task"] is not old
    finally:
        release.set()
        await new_call
    assert "service_update_last_called_task" not in accounts[EMAIL]


@pytest.mark.asyncio
@pytest.mark.parametrize("unload_account", [False, True])
async def test_last_called_waits_for_all_accounts_and_shares_running_refresh(
    unload_account,
):
    """Overlapping calls join one refresh per account, even if a caller cancels."""
    other_email = "other@example.com"
    started = {email: asyncio.Event() for email in (EMAIL, other_email)}
    release = {email: asyncio.Event() for email in started}
    accounts = {
        email: {
            "login_obj": MagicMock(email=email),
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
        }
        for email in started
    }

    async def refresh(login):
        started[login.email].set()
        await release[login.email].wait()

    hass = MagicMock(data={DATA_ALEXAMEDIA: {"accounts": accounts}})
    hass.async_create_task.side_effect = lambda coro, **kwargs: asyncio.create_task(
        coro
    )
    callback = AsyncMock(side_effect=refresh)
    services = AlexaMediaServices(hass, functions={"update_last_called": callback})
    first = asyncio.create_task(
        services.last_call_handler(MagicMock(data={"email": [EMAIL]}))
    )
    await started[EMAIL].wait()
    shared = accounts[EMAIL]["service_update_last_called_task"]
    all_accounts = asyncio.create_task(services.last_call_handler(MagicMock(data={})))
    try:
        await started[other_email].wait()
        assert accounts[EMAIL]["service_update_last_called_task"] is shared
        assert not first.done()
        assert not all_accounts.done()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not shared.done()

        if unload_account:
            with (
                patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
                patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
                patch(
                    "custom_components.alexa_media.close_connections",
                    new_callable=AsyncMock,
                ),
            ):
                assert await async_unload_entry(hass, MagicMock(data={"email": EMAIL}))
            assert shared.cancelled()
            assert EMAIL not in accounts
        else:
            release[EMAIL].set()
            await shared
        assert not all_accounts.done()
        assert callback.await_count == 2
    finally:
        for event in release.values():
            event.set()
        await asyncio.gather(first, all_accounts, return_exceptions=True)
    await all_accounts
    assert all(
        "service_update_last_called_task" not in acct for acct in accounts.values()
    )


@pytest.mark.asyncio
async def test_forced_last_called_dispatches_unchanged_payload():
    """Only the explicit refresh bypasses the probe and redispatches cached history."""
    payload = {
        "serialNumber": "echo",
        "timestamp": 1700000000000,
        "summary": "Echo test",
    }
    trigger = MagicMock()
    lock = asyncio.Lock()
    account = {
        "last_called": payload,
        "last_called_probe_trigger": trigger,
        "last_called_api_lock": lock,
    }
    hass = MagicMock(data={DATA_ALEXAMEDIA: {"accounts": {EMAIL: account}}})
    login = MagicMock(close_requested=False, status={"login_successful": True})
    login.session.closed = False

    async def read_history(login_obj):
        assert lock.locked()
        return payload

    with (
        patch(
            "custom_components.alexa_media.AlexaAPI.get_last_device_serial",
            new=AsyncMock(side_effect=read_history),
        ) as read,
        patch("custom_components.alexa_media.async_dispatcher_send") as dispatch,
    ):
        await _async_update_last_called_global(hass, login, EMAIL)
        trigger.assert_called_once_with("GLOBAL_REFRESH", None)
        read.assert_not_awaited()
        dispatch.assert_not_called()

        await _async_update_last_called_global(hass, login, EMAIL, force=True)
        trigger.assert_called_once()
        read.assert_awaited_once_with(login)
        dispatch.assert_called_once()
        assert dispatch.call_args.args[2] == {"last_called_change": payload}

        read.reset_mock(side_effect=True)
        dispatch.reset_mock()
        account.update(
            last_called_probe_backoff_s=30.0,
            last_called_probe_next_allowed=time.monotonic() + 30.0,
        )
        await _async_update_last_called_global(hass, login, EMAIL, force=True)
        read.assert_not_awaited()

        account["last_called_probe_next_allowed"] = 0.0
        read.side_effect = AlexapyTooManyRequestsError
        await _async_update_last_called_global(hass, login, EMAIL, force=True)
        read.assert_awaited_once_with(login)
        dispatch.assert_not_called()
        assert account["last_called"] == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_backoff", "expected_backoff"),
    [(0.0, 40.0), (40.0, 80.0), (600.0, LAST_CALLED_429_BACKOFF_MAX_S)],
)
async def test_forced_service_shares_429_backoff_until_deadline(
    previous_backoff, expected_backoff
):
    """A forced 429 throttles only the affected account and leaves no retry task."""
    other_email = "other@example.com"
    accounts = {
        email: {
            "login_obj": MagicMock(
                email=email, close_requested=False, status={"login_successful": True}
            ),
            "config_entry": MagicMock(state=ConfigEntryState.LOADED),
            "last_called_api_lock": asyncio.Lock(),
            "last_called_probe_event": asyncio.Event(),
            "last_called_probe_trigger": MagicMock(),
        }
        for email in (EMAIL, other_email)
    }
    for account in accounts.values():
        account["login_obj"].session.closed = False
    account = accounts[EMAIL]
    account.update(
        last_called_probe_backoff_s=previous_backoff,
        last_called_probe_next_allowed=100.0,
    )
    hass = MagicMock(data={DATA_ALEXAMEDIA: {"accounts": accounts}})
    hass.async_create_task.side_effect = lambda coro, **kwargs: asyncio.create_task(
        coro
    )
    clock = MagicMock(wraps=time)
    clock.monotonic.return_value = 100.0
    payload = {
        "serialNumber": "echo",
        "timestamp": 1700000000000,
        "summary": "Echo test",
    }

    async def refresh(login):
        await _async_update_last_called_global(hass, login, login.email, force=True)

    services = AlexaMediaServices(hass, functions={"update_last_called": refresh})
    call = MagicMock(data={"email": [EMAIL]})
    with (
        patch("custom_components.alexa_media.time", clock),
        patch(
            "custom_components.alexa_media.random.uniform", side_effect=[40.0, 2.0]
        ) as jitter,
        patch(
            "custom_components.alexa_media.AlexaAPI.get_last_device_serial",
            new=AsyncMock(side_effect=[AlexapyTooManyRequestsError, payload, payload]),
        ) as read,
        patch("custom_components.alexa_media.async_dispatcher_send") as dispatch,
    ):
        await services.last_call_handler(call)
        deadline = 100.0 + expected_backoff + 2.0
        assert account["last_called_probe_backoff_s"] == expected_backoff
        assert account["last_called_probe_next_allowed"] == deadline
        jitter.assert_any_call(30.0, 63.0)
        jitter.assert_any_call(0.0, min(5.0, expected_backoff * 0.1))
        assert "service_update_last_called_task" not in account
        assert not account["last_called_probe_event"].is_set()
        account["last_called_probe_trigger"].assert_not_called()
        hass.async_create_background_task.assert_not_called()
        dispatch.assert_not_called()

        clock.monotonic.return_value = deadline - 0.001
        await services.last_call_handler(call)
        read.assert_awaited_once_with(account["login_obj"])
        await services.last_call_handler(MagicMock(data={"email": [other_email]}))
        assert read.await_count == 2
        assert read.await_args.args == (accounts[other_email]["login_obj"],)
        assert "last_called_probe_next_allowed" not in accounts[other_email]

        clock.monotonic.return_value = deadline
        await services.last_call_handler(call)
        assert read.await_count == 3
        assert read.await_args.args == (account["login_obj"],)
        assert account["last_called"] == payload
        assert dispatch.call_count == 2


@pytest.mark.asyncio
async def test_forced_last_called_redispatches_newer_cached_payload():
    """A stale direct read cannot replace a newer result already published."""
    payload = {
        "serialNumber": "newer-echo",
        "timestamp": 1700000001000,
        "summary": "Newer command",
    }
    cutoff = 1700000000000
    account = {
        "last_called": payload,
        "last_called_api_lock": asyncio.Lock(),
        "last_called_customer_history_ts": cutoff,
    }
    hass = MagicMock(data={DATA_ALEXAMEDIA: {"accounts": {EMAIL: account}}})
    login = MagicMock(close_requested=False, status={"login_successful": True})
    login.session.closed = False
    stale = {
        "serialNumber": "older-echo",
        "timestamp": "1700000000",
        "summary": "Older command",
    }
    with (
        patch(
            "custom_components.alexa_media.AlexaAPI.get_last_device_serial",
            new=AsyncMock(return_value=stale),
        ) as read,
        patch("custom_components.alexa_media.async_dispatcher_send") as dispatch,
    ):
        await _async_update_last_called_global(hass, login, EMAIL, force=True)

    read.assert_awaited_once_with(login)
    assert account["last_called"] == payload
    assert account["last_called_customer_history_ts"] == cutoff
    dispatch.assert_called_once()
    assert dispatch.call_args.args[2] == {"last_called_change": payload}


@pytest.mark.asyncio
async def test_services_survive_unloading_last_account():
    """Unloading accounts cancels work but keeps the one-time domain services."""
    hass = MagicMock()
    services = AlexaMediaServices(hass, functions={"update_last_called": AsyncMock()})
    other_email = "other@example.com"
    hass.data = {
        DATA_ALEXAMEDIA: {
            "services": services,
            "accounts": {
                EMAIL: {"login_obj": MagicMock()},
                other_email: {"login_obj": MagicMock()},
            },
            "metrics": MagicMock(),
            "notify_service": MagicMock(),
        }
    }
    await services.register()
    registrations = hass.services.async_register.call_count
    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await async_unload_entry(hass, MagicMock(data={"email": EMAIL}))
        assert other_email in hass.data[DATA_ALEXAMEDIA]["accounts"]
        assert await async_unload_entry(hass, MagicMock(data={"email": other_email}))
    assert hass.data[DATA_ALEXAMEDIA]["services"] is services
    assert "accounts" not in hass.data[DATA_ALEXAMEDIA]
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
