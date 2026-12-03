"""Shared test setup for the Alexa Media Player integration.

The unit tests in this tree were written while the integration still kept its
per-account state in ``hass.data[DATA_ALEXAMEDIA]["accounts"]``. Production
code now reads that state from ``ConfigEntry.runtime_data``; this module keeps
the older unit-test fixtures working by providing a read-only bridge to the
legacy dictionary when the test has not registered a config entry.

Tests that exercise setup, reload, unload or removal should use the real
``hass`` fixture and inspect ``entry.runtime_data`` instead.
"""

from __future__ import annotations

import importlib

from custom_components.alexa_media.const import DATA_ALEXAMEDIA

_MODULE_NAMES = (
    "custom_components.alexa_media",
    "custom_components.alexa_media.helpers",
    "custom_components.alexa_media.services",
    "custom_components.alexa_media.notify",
    "custom_components.alexa_media.display",
    "custom_components.alexa_media.config_flow",
    "custom_components.alexa_media.entity",
    "custom_components.alexa_media.alarm_control_panel",
    "custom_components.alexa_media.binary_sensor",
    "custom_components.alexa_media.button",
    "custom_components.alexa_media.light",
    "custom_components.alexa_media.media_player",
    "custom_components.alexa_media.number",
    "custom_components.alexa_media.select",
    "custom_components.alexa_media.sensor",
    "custom_components.alexa_media.switch",
    "custom_components.alexa_media.todo",
)


def _legacy_accounts(hass):
    """Return the legacy account dictionary a unit test may have installed."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return {}
    accounts = (data.get(DATA_ALEXAMEDIA) or {}).get("accounts")
    return accounts if isinstance(accounts, dict) else {}


def _install_legacy_bridge() -> None:
    """Extend the runtime-data lookups with the legacy test dictionary."""
    for module_name in _MODULE_NAMES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:  # pragma: no cover - optional platform modules
            continue
        if getattr(module, "_legacy_account_bridge", False):
            continue

        original_get_account = getattr(module, "get_account", None)
        original_get_account_or_none = getattr(module, "get_account_or_none", None)
        original_iter_accounts = getattr(module, "iter_accounts", None)
        original_iter_runtime = getattr(module, "iter_account_runtime_data", None)

        if original_get_account is not None:

            def get_account(hass, email, url=None, _original=original_get_account):
                try:
                    return _original(hass, email, url)
                except KeyError:
                    accounts = _legacy_accounts(hass)
                    if email in accounts:
                        return accounts[email]
                    raise

            module.get_account = get_account

        if original_get_account_or_none is not None:

            def get_account_or_none(
                hass, email, url=None, _original=original_get_account_or_none
            ):
                account = _original(hass, email, url)
                if account is not None:
                    return account
                return _legacy_accounts(hass).get(email)

            module.get_account_or_none = get_account_or_none

        if original_iter_accounts is not None:

            def iter_accounts(hass, _original=original_iter_accounts):
                accounts = _original(hass)
                if accounts:
                    return accounts
                return list(_legacy_accounts(hass).items())

            module.iter_accounts = iter_accounts

        if original_iter_runtime is not None:

            def iter_account_runtime_data(hass, _original=original_iter_runtime):
                accounts = _original(hass)
                if accounts:
                    return accounts
                return list(_legacy_accounts(hass).values())

            module.iter_account_runtime_data = iter_account_runtime_data

        module._legacy_account_bridge = True


_install_legacy_bridge()
