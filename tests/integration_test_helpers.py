"""Shared setup helpers for the integration edge tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from runtime_test_helpers import install_account

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import CONF_DEBUG, DATA_ALEXAMEDIA, DOMAIN

EMAIL = "edges@example.com"
ECHO = "G090EDGE00000001"


async def _timed_out(*_args, **_kwargs):
    """Raise asyncio.TimeoutError from a real wait_for on an unset event."""
    await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)


class _StopSetup(BaseException):
    """Abort setup_alexa once the requested closure has been captured."""


def _make_login(email: str = EMAIL, url: str = "amazon.com"):
    login = MagicMock()
    login.email = email
    login.url = url
    login.close_requested = False
    login.session.closed = False
    login.status = {"login_successful": True}
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    login.access_token = None
    return login


class _FakeHTTP2:
    """Capture callbacks passed by http2_connect without opening a socket."""

    last: _FakeHTTP2 | None = None
    run_error: BaseException | None = None

    def __init__(self, login, **kwargs):
        self.login = login
        self.callbacks = kwargs
        self.msg_callback = kwargs["msg_callback"]
        self.open_callback = kwargs["open_callback"]
        self.close_callback = kwargs["close_callback"]
        self.error_callback = kwargs["error_callback"]
        self.client = SimpleNamespace(is_closed=False)
        self.last_activity = None
        _FakeHTTP2.last = self

    async def async_run(self):
        if type(self).run_error is not None:
            raise type(self).run_error


class _SetupCapture(SimpleNamespace):
    """Return the objects captured from one setup_alexa run."""

    async def close(self):
        task = self.account.get("last_called_probe_task")
        if task is not None and not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def intercept_last_called_setup(original_create):
    """Replace background task creation and stop before last-called init."""

    def _stop_at_last_called(target, name, *args, **kwargs):
        if name == f"{DOMAIN}_last_called_init":
            target.close()
            raise _StopSetup
        return original_create(target, name, *args, **kwargs)

    return _stop_at_last_called


async def capture_setup(
    hass,
    *,
    login=None,
    account_values: dict | None = None,
    entry_options: dict | None = None,
    metrics=None,
    http2_client=None,
    debug: bool = False,
):
    """Run setup_alexa up to the final background task and capture closures."""
    login = login or _make_login()
    url = getattr(login, "url", None) or "amazon.com"
    values = {"login_obj": login, "http2": None}
    if account_values:
        values.update(account_values)
    hass.data.setdefault(DATA_ALEXAMEDIA, {})
    account = install_account(hass, EMAIL, values, url=url)
    entry = account.config_entry
    options = dict(entry.options or {})
    if entry_options:
        options.update(entry_options)
    if debug:
        options[CONF_DEBUG] = True
    if options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, options=options)

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.set_http2_status = MagicMock()
    captured: dict = {}

    def _coordinator_factory(**kwargs):
        captured.update(kwargs)
        return coordinator

    original_create = hass.async_create_background_task
    _stop_at_last_called = intercept_last_called_setup(original_create)
    forward_entry_setups = AsyncMock()

    patches = [
        patch.object(alexa_media, "_register_account_device"),
        patch.object(alexa_media, "get_metrics", return_value=metrics),
        patch.object(alexa_media, "publish_authentication"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            forward_entry_setups,
        ),
        patch.object(
            hass,
            "async_create_background_task",
            side_effect=_stop_at_last_called,
        ),
        patch.object(
            alexa_media, "AlexaMediaCoordinator", side_effect=_coordinator_factory
        ),
    ]
    if http2_client is not None:
        patches.append(
            patch.object(alexa_media, "HTTP2EchoClient", side_effect=http2_client)
        )
    else:
        patches.append(
            patch.object(alexa_media, "HTTP2EchoClient", side_effect=RuntimeError)
        )
    try:
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
        ):
            with pytest.raises(_StopSetup):
                await alexa_media.setup_alexa(hass, entry, login)
    except Exception:
        raise
    return _SetupCapture(
        account=account,
        entry=entry,
        login=login,
        coordinator=coordinator,
        update_method=captured.get("update_method"),
        runtime_data=getattr(entry, "runtime_data", None),
        forward_entry_setups=forward_entry_setups,
    )
