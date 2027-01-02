"""Additional config-flow tests for the Bronze coverage rule."""

import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta
import logging
import ssl
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError, InvalidURL, web
from aiohttp.test_utils import make_mocked_request
from alexapy import AlexapyConnectionError, AlexapyPyotpInvalidKey
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_URL
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.network import NoURLAvailableError
import httpx
import pytest
from runtime_test_helpers import attach_account, install_account, remove_account
from yarl import URL as YarlURL

from custom_components.alexa_media.config_flow import (
    AlexaMediaAuthorizationCallbackView,
    AlexaMediaAuthorizationProxyView,
    AlexaMediaFlowHandler,
    OptionsFlowHandler,
    configured_instances,
)
from custom_components.alexa_media.const import (
    AUTH_PROXY_NAME,
    CONF_DEBUG,
    CONF_EXCLUDE_DEVICES,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONF_HASS_URL,
    CONF_INCLUDE_DEVICES,
    CONF_OTPSECRET,
    CONF_OTPSECRET_REMOVE,
    CONF_PROXY_WARNING,
    CONF_PUBLIC_URL,
    CONF_QUEUE_DELAY,
    CONF_SECURITYCODE,
    CONF_TOTP_REGISTER,
    DATA_ALEXAMEDIA,
    DEFAULT_HASS_URL,
    DOMAIN,
)

EMAIL = "test@example.com"  # noqa: S105
PASSWORD = "secret"  # noqa: S105  # nosec B105
URL = "amazon.com"
REGISTRATION_UUID = "1234567890abcdef1234567890ababcd"


@pytest.fixture
def registration_integration():
    """Supply integration metadata for flows with a mocked Home Assistant."""
    with patch(
        "custom_components.alexa_media.registration.async_get_integration",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(name="Test Integration"),
    ) as loader:
        yield loader


def _flow() -> AlexaMediaFlowHandler:
    flow = AlexaMediaFlowHandler()
    flow.hass = MagicMock()
    flow.hass.config.country = "US"
    flow.hass.config.path = MagicMock(return_value="/config")
    flow.hass.data = {DATA_ALEXAMEDIA: {"config_flows": {}}}
    flow.hass.async_add_executor_job = asyncio.to_thread
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )
    flow.async_abort = MagicMock(return_value={"type": "abort"})
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    flow.async_external_step = MagicMock(return_value={"type": "external"})
    flow.async_external_step_done = MagicMock(return_value={"type": "done"})
    return flow


def test_configured_instances_and_update_ord_dict():
    """The helper builds titles and merges ordered schemas."""
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = [
        MagicMock(title="one"),
        MagicMock(title="two"),
    ]
    assert configured_instances(hass) == {"one", "two"}

    flow = _flow()
    result = flow._update_ord_dict(
        OrderedDict([("a", 1), ("b", 2)]),
        {"b": 3, "c": 4},
    )
    assert list(result.items()) == [("a", 1), ("b", 3)]


@pytest.mark.asyncio
async def test_import_delegates_to_legacy_step():
    """YAML import uses the legacy user step."""
    flow = _flow()
    flow.async_step_user_legacy = AsyncMock(return_value={"type": "form"})

    assert await flow.async_step_import({"email": EMAIL}) == {"type": "form"}
    flow.async_step_user_legacy.assert_awaited_once_with({"email": EMAIL})


def test_save_user_input_covers_all_branches():
    """All mutable config fields are normalized correctly."""
    flow = _flow()
    flow.config = OrderedDict({CONF_SECURITYCODE: "old", CONF_OTPSECRET: "old"})
    flow._save_user_input_to_config(
        {
            CONF_HASS_URL: "http://ha",
            CONF_SECURITYCODE: "123456",
            CONF_OTPSECRET: " 12 34 ",
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_URL: " amazon.com. au ",
            CONF_PUBLIC_URL: "http://public",
            CONF_SCAN_INTERVAL: timedelta(seconds=90),
            CONF_QUEUE_DELAY: 2.5,
            CONF_INCLUDE_DEVICES: ["kitchen", "office"],
            CONF_EXCLUDE_DEVICES: ["garage"],
            CONF_EXTENDED_ENTITY_DISCOVERY: True,
            CONF_DEBUG: True,
        }
    )

    assert flow.config[CONF_HASS_URL] == "http://ha"
    assert flow.config[CONF_SECURITYCODE] == "123456"
    assert flow.config[CONF_OTPSECRET] == "1234"
    assert flow.config[CONF_URL] == "amazon.com.au"
    assert flow.config[CONF_PUBLIC_URL] == "http://public/"
    assert flow.config[CONF_SCAN_INTERVAL] == 90
    assert flow.config[CONF_INCLUDE_DEVICES] == "kitchen,office"
    assert flow.config[CONF_EXCLUDE_DEVICES] == "garage"
    assert flow.config[CONF_DEBUG] is True

    # Missing security code, blank OTP, empty lists and plain strings.
    flow._save_user_input_to_config(
        {
            CONF_OTPSECRET: "   ",
            CONF_INCLUDE_DEVICES: [],
            CONF_EXCLUDE_DEVICES: "garage, shed",
            CONF_PUBLIC_URL: "",
            CONF_SCAN_INTERVAL: 30,
        }
    )
    assert CONF_SECURITYCODE not in flow.config
    assert CONF_OTPSECRET not in flow.config
    assert flow.config[CONF_INCLUDE_DEVICES] == ""
    assert flow.config[CONF_EXCLUDE_DEVICES] == "garage, shed"
    assert flow.config[CONF_PUBLIC_URL] == ""
    assert flow.config[CONF_SCAN_INTERVAL] == 30

    flow._save_user_input_to_config({CONF_INCLUDE_DEVICES: "office"})
    assert flow.config[CONF_INCLUDE_DEVICES] == "office"


def test_clearing_otp_clears_login_generator():
    """Clearing the OTP field also removes the in-memory TOTP generator."""
    flow = _flow()
    flow.login = MagicMock()
    flow.config = {CONF_OTPSECRET: "OLD-SECRET"}

    flow._save_user_input_to_config({CONF_OTPSECRET: ""})

    assert CONF_OTPSECRET not in flow.config
    flow.login.set_totp.assert_called_once_with("")

    flow.login = None
    flow._save_user_input_to_config({CONF_OTPSECRET: ""})


def test_clearing_otp_keeps_a_shared_login_generator():
    """A loaded login keeps its generator until the entry reloads."""
    flow = _flow()
    loaded = MagicMock()
    flow.login = loaded
    flow._loaded_login = loaded
    flow.config = {CONF_OTPSECRET: "OLD-SECRET"}

    flow._save_user_input_to_config({CONF_OTPSECRET: ""})

    assert CONF_OTPSECRET not in flow.config
    loaded.set_totp.assert_not_called()


def test_remove_otp_checkbox_clears_secret_and_generator():
    """The explicit remove checkbox clears the secret and the live generator."""
    flow = _flow()
    flow.login = MagicMock()
    flow.config = {CONF_OTPSECRET: "OLD-SECRET"}

    flow._save_user_input_to_config({CONF_OTPSECRET_REMOVE: True})

    assert CONF_OTPSECRET not in flow.config
    flow.login.set_totp.assert_called_once_with("")

    # An omitted OTP field means unchanged, not removed.
    flow.login = MagicMock()
    flow.config = {CONF_OTPSECRET: "KEEP-SECRET"}
    flow._save_user_input_to_config({})
    assert flow.config[CONF_OTPSECRET] == "KEEP-SECRET"
    flow.login.set_totp.assert_not_called()


def test_update_schema_defaults_uses_saved_config():
    """The legacy schema reflects the current config and security code."""
    flow = _flow()
    flow.config = {
        CONF_URL: "amazon.co.uk",
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: PASSWORD,
        CONF_PUBLIC_URL: "http://ha/",
        CONF_INCLUDE_DEVICES: "kitchen",
        CONF_EXCLUDE_DEVICES: "garage",
        CONF_SCAN_INTERVAL: 45,
        CONF_QUEUE_DELAY: 2.0,
        CONF_EXTENDED_ENTITY_DISCOVERY: True,
        CONF_DEBUG: True,
    }
    flow.securitycode = "123456"

    schema = flow._update_schema_defaults()

    assert isinstance(schema, OrderedDict)
    assert len(schema) == len(flow.data_schema)
    assert any(
        callable(getattr(key, "default", None)) and key.default() == "123456"
        for key in schema
    )


@pytest.mark.asyncio
async def test_proxy_warning_both_paths():
    """Declining the warning goes back; accepting starts the proxy."""
    flow = _flow()
    flow.proxy_schema = OrderedDict()

    result = await flow.async_step_proxy_warning({CONF_PROXY_WARNING: False})
    assert result["type"] == "form"

    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})
    result = await flow.async_step_proxy_warning({CONF_PROXY_WARNING: True})
    assert result == {"type": "external"}


@pytest.mark.asyncio
async def test_totp_register_both_paths():
    """Declining TOTP shows a fresh code; accepting continues."""
    flow = _flow()
    flow.login = MagicMock()
    flow.login.get_totp_token.return_value = "123456"
    flow.login.email = EMAIL
    flow.login.url = URL

    result = await flow.async_step_totp_register({CONF_TOTP_REGISTER: False})
    assert result["type"] == "form"
    flow.login.get_totp_token.assert_called_once()

    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})
    result = await flow.async_step_totp_register({CONF_TOTP_REGISTER: True})
    assert result == {"type": "external"}


@pytest.mark.asyncio
async def test_process_step_both_paths():
    """Process dispatches to the user form or login test."""
    flow = _flow()
    flow.async_step_user = AsyncMock(return_value={"type": "form"})
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})

    assert await flow.async_step_process("user", {CONF_EMAIL: EMAIL}) == {
        "type": "form"
    }
    flow.async_step_user.assert_awaited_once_with(user_input=None)

    assert await flow.async_step_process("user", None) == {"type": "create_entry"}
    flow._test_login.assert_awaited_once()


@pytest.mark.asyncio
async def test_finish_proxy_failure_aborts():
    """A failed login aborts the flow."""
    flow = _flow()
    flow.login = MagicMock()
    flow.login.test_loggedin = AsyncMock(return_value=False)

    assert await flow.async_step_finish_proxy() == {"type": "abort"}
    flow.async_abort.assert_called_once_with(reason="login_failed")


@pytest.mark.asyncio
async def test_check_proxy_removes_handler_and_finishes():
    """Checking the proxy removes the flow handler."""
    flow = _flow()
    flow.login = MagicMock(email=EMAIL, url=URL)
    proxy_view = MagicMock()
    proxy_view.handlers = {"flow": MagicMock()}
    flow.hass.data["auth:alexamedia:proxy"] = proxy_view
    flow.flow_id = "flow"

    assert await flow.async_step_check_proxy() == {"type": "done"}
    assert "flow" not in proxy_view.handlers


def _login(status=None):
    login = MagicMock()
    login.email = EMAIL
    login.url = URL
    login.password = PASSWORD
    login.status = status or {}
    login.session.closed = False
    login.get_totp_token.return_value = "123456"
    login.login = AsyncMock()
    login.close = AsyncMock()
    login.reported_account_domain = None
    login.access_token = "access"  # noqa: S105  # nosec B105
    login.refresh_token = "refresh"  # noqa: S105  # nosec B105
    login.expires_in = 3600
    login.mac_dms = "mac"
    login.code_verifier = "verifier"
    login.authorization_code = "code"  # nosec B105
    return login


@pytest.mark.asyncio
async def test_legacy_step_without_input_and_duplicate(registration_integration):
    """The legacy step shows a form and rejects an existing account."""
    flow = _flow()
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    assert (await flow.async_step_user_legacy(None))["type"] == "form"

    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    with patch(
        "custom_components.alexa_media.config_flow.configured_instances",
        return_value={f"{EMAIL} - {URL}"},
    ):
        result = await flow.async_step_user_legacy(
            {
                CONF_EMAIL: EMAIL,
                CONF_URL: URL,
                CONF_PASSWORD: PASSWORD,
                CONF_DEBUG: False,
            }
        )
    assert result["type"] == "form"
    assert result["errors"] == {CONF_EMAIL: "identifier_exists"}

    # Recover by changing the account, then finish the flow.
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})
    with (
        patch(
            "custom_components.alexa_media.config_flow.configured_instances",
            return_value=set(),
        ),
        patch(
            "custom_components.alexa_media.config_flow.calculate_uuid",
            new_callable=AsyncMock,
            return_value={"uuid": REGISTRATION_UUID},
        ),
        patch(
            "custom_components.alexa_media.config_flow.AlexaLogin",
            return_value=_login(),
        ),
    ):
        result = await flow.async_step_user_legacy(
            {
                CONF_EMAIL: EMAIL,
                CONF_URL: "amazon.co.uk",
                CONF_PASSWORD: PASSWORD,
                CONF_DEBUG: False,
            }
        )
    assert result == {"type": "create_entry"}
    registration_integration.assert_awaited_once_with(flow.hass, DOMAIN)


@pytest.mark.asyncio
async def test_legacy_reuses_loaded_login_and_resumes_status():
    """A loaded login can be reused without creating a new AlexaLogin."""
    flow = _flow()
    existing = _login({"login_successful": True})
    install_account(flow.hass, EMAIL, {"login_obj": existing})
    flow.config = {
        "reauth": True,
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})

    result = await flow.async_step_user_legacy(
        {CONF_EMAIL: EMAIL, CONF_URL: URL, CONF_PASSWORD: PASSWORD}
    )

    assert result == {"type": "create_entry"}
    assert flow.login is existing
    existing.login.assert_not_awaited()
    flow._test_login.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_otp_branches():
    """Valid and empty OTP secrets produce the right forms."""
    flow = _flow()
    flow.login = _login()
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    result = await flow.async_step_user_legacy(
        {
            CONF_EMAIL: EMAIL,
            CONF_URL: URL,
            CONF_PASSWORD: PASSWORD,
            CONF_OTPSECRET: "1234",
        }
    )
    assert result["type"] == "form"
    assert "message" in result["description_placeholders"]

    flow.login.get_totp_token.return_value = ""
    result = await flow.async_step_user_legacy(
        {
            CONF_EMAIL: EMAIL,
            CONF_URL: URL,
            CONF_PASSWORD: PASSWORD,
            CONF_OTPSECRET: "1234",
        }
    )
    assert result["errors"] == {"base": "2fa_key_invalid"}


@pytest.mark.asyncio
async def test_legacy_login_and_error_paths():
    """Legacy login handles success and the three exception branches."""
    flow = _flow()
    flow.login = _login()
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    assert await flow.async_step_user_legacy({CONF_EMAIL: EMAIL}) == {
        "type": "create_entry"
    }
    flow.login.login.assert_awaited_once()

    flow.login.login.side_effect = AlexapyConnectionError("down")
    result = await flow.async_step_user_legacy({CONF_EMAIL: EMAIL})
    assert result["errors"] == {"base": "connection_error"}

    flow.login.login.side_effect = AlexapyPyotpInvalidKey("bad key")
    result = await flow.async_step_user_legacy({CONF_EMAIL: EMAIL})
    assert result["errors"] == {"base": "2fa_key_invalid"}

    flow.login.login.side_effect = RuntimeError("boom")
    result = await flow.async_step_user_legacy({CONF_EMAIL: EMAIL})
    assert result["errors"] == {"base": "unknown_error"}

    flow.config[CONF_DEBUG] = True
    with pytest.raises(RuntimeError):
        await flow.async_step_user_legacy({CONF_EMAIL: EMAIL})

    # Recover after the user fixes the problem: the same flow finishes.
    flow.config[CONF_DEBUG] = False
    flow.login.login.side_effect = None
    assert await flow.async_step_user_legacy({CONF_EMAIL: EMAIL}) == {
        "type": "create_entry"
    }


@pytest.mark.asyncio
async def test_reauth_automatic_and_manual_paths():
    """Reauth either shows the form (recent login) or retries automatically."""
    flow = _flow()
    flow.context = {"entry_id": "entry"}
    flow.hass.config_entries.async_get_entry.return_value = MagicMock()
    flow.config = {CONF_EMAIL: EMAIL}
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    login = _login()
    login.stats = {"login_timestamp": __import__("datetime").datetime.now()}
    flow.login = login
    result = await flow.async_step_reauth(None)
    assert result["type"] == "form"
    assert result["description_placeholders"]["message"] == "REAUTH"

    login.stats = {
        "login_timestamp": __import__("datetime").datetime.now()
        - __import__("datetime").timedelta(minutes=5)
    }
    flow.async_step_user_legacy = AsyncMock(return_value={"type": "create_entry"})
    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow.async_step_reauth(None)
    assert result == {"type": "create_entry"}
    flow.async_step_user_legacy.assert_awaited_once()


@pytest.mark.asyncio
async def test_test_login_success_pops_ephemeral_fields():
    """Successful login removes security code and hass_url before saving."""
    flow = _flow()
    flow.login = _login({"login_successful": True})
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_SECURITYCODE: "123456",
        CONF_HASS_URL: DEFAULT_HASS_URL,
        CONF_DEBUG: True,
        CONF_QUEUE_DELAY: 2.0,
    }
    flow.async_set_unique_id = AsyncMock(return_value=None)
    flow._abort_if_unique_id_configured = MagicMock()
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})

    result = await flow._test_login()

    assert result == {"type": "create_entry"}
    assert CONF_SECURITYCODE not in flow.config
    assert CONF_HASS_URL not in flow.config
    flow.async_set_unique_id.assert_awaited_once_with(f"{EMAIL} - {URL}")
    entry_data = flow.async_create_entry.call_args.kwargs["data"]
    entry_options = flow.async_create_entry.call_args.kwargs["options"]
    assert entry_data[CONF_EMAIL] == EMAIL
    assert CONF_DEBUG not in entry_data
    assert CONF_QUEUE_DELAY not in entry_data
    assert entry_options == {CONF_DEBUG: True, CONF_QUEUE_DELAY: 2.0}


@pytest.mark.asyncio
async def test_reauth_success_applies_otp_removal_to_a_borrowed_login():
    """A login borrowed from setup loses its generator once it authenticates."""
    flow = _flow()
    flow.login = _login({"login_successful": True})
    flow._loaded_login = flow.login
    flow.explicitly_removed.add(CONF_OTPSECRET)
    existing = MagicMock(entry_id="entry", data={CONF_EMAIL: EMAIL}, options={})
    flow.reauth_entry = existing
    flow.config = {CONF_EMAIL: EMAIL}
    flow.hass.config_entries.async_reload = AsyncMock()
    flow.hass.config_entries.async_entries.return_value = []
    flow.hass.bus.async_fire = MagicMock()

    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        await flow._test_login()

    flow.login.set_totp.assert_called_once_with("")


@pytest.mark.asyncio
async def test_test_login_reauth_account_ownership_and_email_move():
    """Reauth rejects a runtime account owned by another entry and moves email."""
    flow = _flow()
    flow.login = _login({"login_successful": True})
    existing = MagicMock()
    existing.entry_id = "entry"
    existing.data = {CONF_EMAIL: EMAIL}
    flow.reauth_entry = existing
    flow.config = {CONF_EMAIL: EMAIL}
    flow.hass.config_entries.async_reload = AsyncMock()
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.bus.async_fire = MagicMock()
    flow.async_abort = MagicMock(return_value={"type": "abort"})

    install_account(flow.hass, EMAIL, {"config_entry": MagicMock(entry_id="other")})
    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        result = await flow._test_login()
    assert result == {"type": "abort"}
    flow.async_abort.assert_called_with(reason="already_configured")

    # Same account email, existing runtime account: update the login object.
    flow.async_abort.reset_mock()
    attach_account(existing, {"login_obj": None})
    flow.hass.config_entries.async_entries.return_value = [existing]
    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        result = await flow._test_login()
    assert result == {"type": "abort"}
    flow.async_abort.assert_called_with(reason="reauth_successful")


@pytest.mark.asyncio
async def test_test_login_securitycode_and_failure_branches():
    """Security-code, login-failure and error-message branches are covered."""
    flow = _flow()
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )
    flow.async_step_user_legacy = AsyncMock(return_value={"type": "create_entry"})
    flow.async_abort = MagicMock(return_value={"type": "abort"})
    flow.login = _login({"securitycode_required": True})
    flow.automatic_steps = 0
    flow.securitycode = None
    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow._test_login()
    assert result == {"type": "create_entry"}
    flow.async_step_user_legacy.assert_awaited_once()

    flow.login = _login({"login_failed": "bad"})
    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        result = await flow._test_login()
    assert result == {"type": "abort"}

    flow.login = _login(
        {
            "error_message": "There was a problem\n            "
            "Enter a valid email or mobile number\n          "
        }
    )
    flow.automatic_steps = 0
    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow._test_login()
    assert result == {"type": "create_entry"}

    flow.login = _login({"error_message": "some other error"})
    result = await flow._test_login()
    assert result["type"] == "form"

    # Recover after the user fixes the credentials and finish the flow.
    flow.login = _login({"login_successful": True})
    flow.async_set_unique_id = AsyncMock(return_value=None)
    flow._abort_if_unique_id_configured = MagicMock()
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    assert await flow._test_login() == {"type": "create_entry"}


class _ResponseContext:
    def __init__(self, status=200):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _SessionContext:
    def __init__(self, status=200, exc=None):
        self.status = status
        self.exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def get(self, _url):
        if self.exc:
            raise self.exc
        return _ResponseContext(self.status)


def _user_input(**overrides):
    data = {
        CONF_URL: URL,
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: PASSWORD,
        CONF_HASS_URL: "http://ha",
        CONF_DEBUG: False,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_user_step_url_detection_failures():
    """Missing internal and external URLs fall back to the form defaults."""
    flow = _flow()
    with patch(
        "custom_components.alexa_media.config_flow.get_url",
        side_effect=NoURLAvailableError,
    ):
        result = await flow.async_step_user(None)
    assert result["type"] == "form"


@pytest.mark.asyncio
async def test_user_step_reuses_loaded_login_and_creates_proxy():
    """A loaded login skips AlexaLogin creation and starts the proxy."""
    flow = _flow()
    login = _login()
    flow.login = None
    install_account(flow.hass, EMAIL, {"login_obj": login})
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})
    flow.explicitly_removed.add(CONF_OTPSECRET)

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
    ):
        result = await flow.async_step_user(_user_input())

    assert result == {"type": "external"}
    assert flow.login is login
    # The loaded login is shared with the running entry; its generator is only
    # replaced when the entry reloads with the updated data.
    login.set_totp.assert_not_called()


@pytest.mark.asyncio
async def test_user_step_creates_login_when_none_loaded(registration_integration):
    """A new AlexaLogin is created when no loaded login exists."""
    flow = _flow()
    flow.login = None
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    new_login = _login()
    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
        patch(
            "custom_components.alexa_media.config_flow.calculate_uuid",
            new_callable=AsyncMock,
            return_value={"uuid": REGISTRATION_UUID},
        ),
        patch(
            "custom_components.alexa_media.config_flow.AlexaLogin",
            return_value=new_login,
        ) as login_cls,
    ):
        result = await flow.async_step_user(_user_input())

    assert result == {"type": "external"}
    login_cls.assert_called_once()
    assert login_cls.call_args.kwargs["app_name"] == "Test Integration 1234****abcd"
    registration_integration.assert_awaited_once_with(flow.hass, DOMAIN)
    assert flow.login is new_login


@pytest.mark.asyncio
async def test_user_step_requires_hass_url():
    """A missing hass_url with no detected URL returns the user form."""
    flow = _flow()
    flow.login = _login()
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    calls = []

    def _get_url(_hass, **kwargs):
        calls.append(kwargs)
        if kwargs.get("prefer_external"):
            raise NoURLAvailableError
        return "http://ha"

    with patch(
        "custom_components.alexa_media.config_flow.get_url", side_effect=_get_url
    ):
        result = await flow.async_step_user(_user_input(**{CONF_HASS_URL: None}))

    assert result["type"] == "form"
    assert any(call.get("prefer_external") for call in calls)


@pytest.mark.asyncio
async def test_user_step_empty_hass_url_is_detected():
    """An empty hass_url triggers automatic detection like a missing value."""
    flow = _flow()
    flow.login = _login()
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ) as get_url,
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
    ):
        result = await flow.async_step_user(_user_input(**{CONF_HASS_URL: ""}))

    assert result == {"type": "external"}
    assert flow.config[CONF_HASS_URL] == "http://ha"
    assert any(call.kwargs.get("prefer_external") for call in get_url.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [ClientConnectionError("down"), InvalidURL("bad")])
async def test_user_step_url_check_errors_return_warning(exc):
    """Connection and invalid-URL errors return the proxy warning form."""
    flow = _flow()
    flow.login = _login()
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(exc=exc),
        ),
    ):
        result = await flow.async_step_user(_user_input())

    assert result["type"] == "form"
    assert result["step_id"] == "proxy_warning"


@pytest.mark.asyncio
async def test_user_step_otp_registration_form():
    """A generated OTP opens the TOTP registration step."""
    flow = _flow()
    flow.login = _login()
    flow.login.get_totp_token.return_value = "123456"
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
    ):
        result = await flow.async_step_user(_user_input(**{CONF_OTPSECRET: "1234"}))

    assert result["type"] == "form"
    assert result["step_id"] == "totp_register"


@pytest.mark.asyncio
async def test_start_proxy_invalid_url_and_missing_session():
    """Proxy setup handles an invalid URL and a missing session."""
    flow = _flow()
    flow.login = _login()
    flow.proxy = None
    flow.config = {CONF_HASS_URL: "http://ha"}

    with patch(
        "custom_components.alexa_media.config_flow.AlexaProxy",
        side_effect=ValueError("bad url"),
    ):
        result = await flow.async_step_start_proxy()
    assert result["errors"] == {"base": "invalid_url"}

    flow.proxy = MagicMock()
    flow.proxy.session = None
    flow.proxy.change_login = MagicMock()
    flow.proxy.access_url.return_value = YarlURL("http://proxy")
    flow.proxy.all_handler = MagicMock()
    flow.flow_id = "flow"
    flow.hass.data = {}
    flow.hass.http.register_view = MagicMock()
    flow.async_external_step = MagicMock(return_value={"type": "external"})

    result = await flow.async_step_start_proxy()
    assert result == {"type": "external"}


@pytest.mark.asyncio
async def test_start_proxy_loads_certificates_off_the_event_loop():
    """Building the login proxy doesn't read TLS certificates in the event loop."""
    flow = _flow()
    flow.login = _login()
    flow.login.start_url = YarlURL("https://www.amazon.com/ap/signin")
    flow.proxy = None
    flow.flow_id = "flow"
    flow.config = {CONF_HASS_URL: "http://ha"}
    threads = []
    load_verify_locations = ssl.SSLContext.load_verify_locations

    def record_thread(context, *args, **kwargs):
        threads.append(threading.current_thread())
        return load_verify_locations(context, *args, **kwargs)

    with patch.object(ssl.SSLContext, "load_verify_locations", record_thread):
        result = await flow.async_step_start_proxy()

    assert result == {"type": "external"}
    assert threads
    assert threading.current_thread() not in threads
    await flow.proxy.session.aclose()


def _request(hass, path="/auth/alexamedia/proxy/flow?config_flow_id=flow", **kwargs):
    app = web.Application()
    app["hass"] = hass
    return make_mocked_request("GET", path, app=app, **kwargs)


@pytest.mark.asyncio
async def test_proxy_view_debug_logging_and_errors(caplog):
    """The proxy wrapper logs redacted data and maps handler errors."""
    caplog.set_level(logging.DEBUG, logger="custom_components.alexa_media.config_flow")
    hass = MagicMock()
    hass.config_entries.flow.async_progress.return_value = [
        {"flow_id": "flow", "handler": DOMAIN}
    ]
    view = AlexaMediaAuthorizationProxyView()
    auth_secret = "auth-header-sentinel"  # nosec B105
    cookie_secret = "set-cookie-sentinel"  # nosec B105
    handler = AsyncMock(
        return_value=web.Response(text="ok", headers={"Set-Cookie": cookie_secret})
    )
    view.handlers["flow"] = handler
    request = _request(hass, headers={"Authorization": auth_secret})

    response = await view.check_auth()(request, config_flow_id="flow")
    assert response.text == "ok"
    assert auth_secret not in caplog.text
    assert cookie_secret not in caplog.text
    assert "'Authorization': '***'" in caplog.text
    assert "'Set-Cookie': '***'" in caplog.text

    handler.side_effect = httpx.ConnectError("down")
    response = await view.check_auth()(request, config_flow_id="flow")
    assert "Connection Error" in response.text

    handler.side_effect = web.HTTPFound("/redirect")
    with pytest.raises(web.HTTPFound):
        await view.check_auth()(request, config_flow_id="flow")

    handler.side_effect = RuntimeError("boom")
    response = await view.check_auth()(request, config_flow_id="flow")
    assert "unexpected error" in response.text.lower()


@pytest.mark.asyncio
async def test_proxy_view_rejects_missing_or_mismatched_flow():
    """Missing, mismatched and unknown flows are unauthorized."""
    hass = MagicMock()
    hass.config_entries.flow.async_progress.return_value = []
    view = AlexaMediaAuthorizationProxyView()
    request = _request(hass)

    with pytest.raises(Unauthorized):
        await view.check_auth()(request)
    with pytest.raises(Unauthorized):
        await view.check_auth()(request, config_flow_id="other")
    with pytest.raises(Unauthorized):
        await view.check_auth()(request, config_flow_id="flow")


@pytest.mark.asyncio
async def test_callback_view_success_and_bad_flow():
    """The callback configures the flow and rejects invalid flow IDs."""
    hass = MagicMock()
    hass.config_entries.flow.async_configure = AsyncMock()
    view = AlexaMediaAuthorizationCallbackView()
    request = _request(hass, path="/auth/alexamedia/callback?flow_id=flow")

    response = await view.get(request)
    assert "Success" in response.text
    hass.config_entries.flow.async_configure.assert_awaited_once()

    bad = _request(hass, path="/auth/alexamedia/callback")
    with pytest.raises(web.HTTPBadRequest):
        await view.get(bad)


@pytest.mark.asyncio
async def test_user_step_invalid_otp_key(registration_integration):
    """An invalid OTP key creating a login returns the user form error."""
    flow = _flow()
    flow.login = None
    flow.config = {}
    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})
    new_login = _login()

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.calculate_uuid",
            new_callable=AsyncMock,
            return_value={"uuid": REGISTRATION_UUID},
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
        patch(
            "custom_components.alexa_media.config_flow.AlexaLogin",
            side_effect=AlexapyPyotpInvalidKey("bad"),
        ) as login_cls,
    ):
        result = await flow.async_step_user(_user_input(**{CONF_OTPSECRET: "bad"}))
        assert result["errors"] == {"base": "2fa_key_invalid"}

        # Recover after the user removes the invalid key.
        login_cls.side_effect = None
        login_cls.return_value = new_login
        result = await flow.async_step_user(_user_input(**{CONF_OTPSECRET: ""}))

    assert result == {"type": "external"}
    assert login_cls.call_args.kwargs["otp_secret"] == ""
    assert registration_integration.await_count == 2


@pytest.mark.asyncio
async def test_legacy_creates_login_when_no_loaded_account(registration_integration):
    """The legacy step creates a login when the runtime account is absent."""
    flow = _flow()
    flow.login = None
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    new_login = _login()
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})

    with (
        patch(
            "custom_components.alexa_media.config_flow.calculate_uuid",
            new_callable=AsyncMock,
            return_value={"uuid": REGISTRATION_UUID},
        ),
        patch(
            "custom_components.alexa_media.config_flow.AlexaLogin",
            return_value=new_login,
        ) as login_cls,
    ):
        result = await flow.async_step_user_legacy(
            {CONF_EMAIL: EMAIL, CONF_URL: URL, CONF_PASSWORD: PASSWORD}
        )

    assert result == {"type": "create_entry"}
    assert flow.login is new_login
    assert login_cls.call_args.kwargs["app_name"] == "Test Integration 1234****abcd"
    registration_integration.assert_awaited_once_with(flow.hass, DOMAIN)


@pytest.mark.asyncio
async def test_reauth_reuses_loaded_login_and_handles_missing_account():
    """Reauth reuses a loaded login and handles a missing account."""
    flow = _flow()
    flow.context = {"entry_id": "entry"}
    flow.hass.config_entries.async_get_entry.return_value = MagicMock()
    flow.config = {CONF_EMAIL: EMAIL}
    login = _login()
    login.stats = {
        "login_timestamp": __import__("datetime").datetime.now()
        - __import__("datetime").timedelta(minutes=5)
    }
    install_account(flow.hass, EMAIL, {"login_obj": login})
    flow.async_step_user_legacy = AsyncMock(return_value={"type": "create_entry"})

    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow.async_step_reauth(None)
    assert result == {"type": "create_entry"}
    assert flow.login is login

    # No runtime account: the KeyError branch leaves login unset.
    remove_account(flow.hass, EMAIL)
    flow.login = None
    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow.async_step_reauth(None)
    assert result == {"type": "create_entry"}
    assert flow.login is None


@pytest.mark.asyncio
async def test_test_login_securitycode_saved_and_fallback():
    """A saved security code is submitted, and an empty code is not generated."""
    flow = _flow()
    flow.async_step_user_legacy = AsyncMock(return_value={"type": "create_entry"})
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )
    flow.login = _login({"securitycode_required": True})
    flow.login.get_totp_token.return_value = ""
    flow.securitycode = "654321"
    flow.automatic_steps = 0

    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        result = await flow._test_login()
    assert result == {"type": "create_entry"}
    assert flow.async_step_user_legacy.call_args.kwargs["user_input"] == {
        CONF_SECURITYCODE: "654321"
    }


def test_options_flow_legacy_ha_version_sets_entry():
    """Older Home Assistant versions receive config_entry in __init__."""
    entry = MagicMock()
    with (
        patch("custom_components.alexa_media.config_flow.HAVERSION", "2024.1.0"),
        patch.object(
            config_entries.OptionsFlow,
            "config_entry",
            property(
                lambda self: self._config_entry,
                lambda self, value: setattr(self, "_config_entry", value),
            ),
        ),
    ):
        flow = OptionsFlowHandler(entry)

    assert flow._config_entry is entry


@pytest.mark.asyncio
async def test_options_flow_factory_and_empty_form():
    """The options flow can be created and shows the form without input."""
    entry = MagicMock()
    entry.options = {}
    entry.data = {}

    flow = OptionsFlowHandler(entry)
    flow.hass = MagicMock()
    flow.handler = entry.entry_id
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow._config_entry = entry
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    assert isinstance(
        AlexaMediaFlowHandler.async_get_options_flow(entry), OptionsFlowHandler
    )
    result = await flow.async_step_init()
    assert result["type"] == "form"
    flow.async_show_form.assert_called_once()


@pytest.mark.asyncio
async def test_reauth_closes_the_displaced_login_after_reload():
    """The loaded login replaced by a successful reauth is closed once."""
    flow = _flow()
    loaded = _login()
    flow.login = loaded
    flow._loaded_login = loaded
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    assert flow._displaced_login is loaded
    flow.login = _login()
    await flow._close_displaced_login()
    loaded.close.assert_awaited_once()
    assert flow._displaced_login is None

    flow._displaced_login = flow.login
    await flow._close_displaced_login()
    flow.login.close.assert_not_awaited()

    failing = _login()
    failing.close.side_effect = RuntimeError("boom")
    flow.login = None
    flow._displaced_login = failing
    await flow._close_displaced_login()
    assert flow._displaced_login is None


@pytest.mark.asyncio
async def test_drop_changed_login_closes_only_a_flow_owned_login():
    """A borrowed login stays open when the submitted email changes."""
    flow = _flow()
    owned = _login()
    flow.login = owned
    flow._loaded_login = None
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    owned.close.assert_awaited_once()
    assert flow.login is None

    flow = _flow()
    shared = _login()
    flow.login = shared
    flow._loaded_login = shared
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    shared.close.assert_not_awaited()
    assert flow.login is None


def test_reuse_login_for_requires_a_complete_match():
    """Reuse only returns a login owned by this email, entry and marketplace."""
    flow = _flow()
    flow.config = {CONF_EMAIL: EMAIL, CONF_URL: URL}
    assert flow._reuse_login_for(None) is None
    assert flow._reuse_login_for(EMAIL) is None

    runtime = install_account(flow.hass, EMAIL, {})
    assert flow._reuse_login_for(EMAIL) is None

    runtime["login_obj"] = MagicMock(email="other@example.com", url=URL)
    assert flow._reuse_login_for(EMAIL) is None

    login = MagicMock(email=EMAIL, url=URL)
    runtime["login_obj"] = login
    flow.reauth_entry = MagicMock(entry_id="different", data={CONF_URL: URL})
    assert flow._reuse_login_for(EMAIL) is None

    flow.reauth_entry = runtime.config_entry
    assert flow._reuse_login_for(EMAIL) is login


@pytest.mark.asyncio
async def test_reauth_rejects_a_runtime_account_owned_by_another_entry():
    """A runtime record owned by another entry cannot be reauthorized."""
    flow = _flow()
    flow.login = _login(status={"login_successful": True})
    flow.config = {CONF_EMAIL: EMAIL, CONF_URL: URL, "reauth": True}
    install_account(
        flow.hass,
        EMAIL,
        {"login_obj": MagicMock(email=EMAIL, url=URL)},
    )
    flow.reauth_entry = MagicMock(
        entry_id="different",
        data={CONF_URL: URL},
        options={},
        unique_id=f"{EMAIL} - {URL}",
    )
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock()

    await flow._test_login()

    flow.async_abort.assert_called_once_with(reason="already_configured")
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_reauth_closes_the_displaced_login_after_reload():
    """The loaded login replaced by a successful reauth is closed once."""
    flow = _flow()
    loaded = _login()
    flow.login = loaded
    flow._loaded_login = loaded
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    assert flow._displaced_login is loaded
    flow.login = _login()
    await flow._close_displaced_login()
    loaded.close.assert_awaited_once()
    assert flow._displaced_login is None

    flow._displaced_login = flow.login
    await flow._close_displaced_login()
    flow.login.close.assert_not_awaited()

    failing = _login()
    failing.close.side_effect = RuntimeError("boom")
    flow.login = None
    flow._displaced_login = failing
    await flow._close_displaced_login()
    assert flow._displaced_login is None


@pytest.mark.asyncio
async def test_drop_changed_login_closes_only_a_flow_owned_login():
    """A borrowed login stays open when the submitted email changes."""
    flow = _flow()
    owned = _login()
    flow.login = owned
    flow._loaded_login = None
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    owned.close.assert_awaited_once()
    assert flow.login is None

    flow = _flow()
    shared = _login()
    flow.login = shared
    flow._loaded_login = shared
    flow.config = {CONF_EMAIL: "new@example.com"}

    await flow._drop_changed_login()

    shared.close.assert_not_awaited()
    assert flow.login is None


def test_reuse_login_for_requires_a_complete_match():
    """Reuse only returns a login owned by this email, entry and marketplace."""
    flow = _flow()
    flow.config = {CONF_EMAIL: EMAIL, CONF_URL: URL}
    assert flow._reuse_login_for(None) is None
    assert flow._reuse_login_for(EMAIL) is None

    runtime = install_account(flow.hass, EMAIL, {})
    assert flow._reuse_login_for(EMAIL) is None

    runtime["login_obj"] = MagicMock(email="other@example.com", url=URL)
    assert flow._reuse_login_for(EMAIL) is None

    login = MagicMock(email=EMAIL, url=URL)
    runtime["login_obj"] = login
    flow.reauth_entry = MagicMock(entry_id="different", data={CONF_URL: URL})
    assert flow._reuse_login_for(EMAIL) is None

    flow.reauth_entry = runtime.config_entry
    assert flow._reuse_login_for(EMAIL) is login


@pytest.mark.asyncio
async def test_user_step_clears_totp_for_a_flow_owned_login():
    """A flow-owned login loses its generator when the OTP is removed."""
    flow = _flow()
    login = _login()
    flow.login = login
    flow._loaded_login = None
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_URL: URL,
        CONF_PASSWORD: PASSWORD,
        CONF_DEBUG: False,
    }
    flow.explicitly_removed.add(CONF_OTPSECRET)
    flow.async_step_start_proxy = AsyncMock(return_value={"type": "external"})

    with (
        patch(
            "custom_components.alexa_media.config_flow.get_url",
            return_value="http://ha",
        ),
        patch(
            "custom_components.alexa_media.config_flow.ClientSession",
            return_value=_SessionContext(200),
        ),
    ):
        result = await flow.async_step_user(_user_input())

    assert result == {"type": "external"}
    login.set_totp.assert_called_once_with("")


@pytest.mark.asyncio
async def test_reauth_rejects_a_runtime_account_owned_by_another_entry():
    """A runtime record owned by another entry cannot be reauthorized."""
    flow = _flow()
    flow.login = _login(status={"login_successful": True})
    flow.config = {CONF_EMAIL: EMAIL, CONF_URL: URL, "reauth": True}
    install_account(
        flow.hass,
        EMAIL,
        {"login_obj": MagicMock(email=EMAIL, url=URL)},
    )
    flow.reauth_entry = MagicMock(
        entry_id="different",
        data={CONF_URL: URL},
        options={},
        unique_id=f"{EMAIL} - {URL}",
    )
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock()

    await flow._test_login()

    flow.async_abort.assert_called_once_with(reason="already_configured")
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_reauth_submitted_email_replaces_selected_login(registration_integration):
    """Submitting a new email must not reuse the previously selected login."""
    flow = _flow()
    flow.context = {"entry_id": "entry"}
    old_login = _login()
    old_login.stats = {
        "login_timestamp": __import__("datetime").datetime.now()
        - __import__("datetime").timedelta(minutes=5)
    }
    install_account(flow.hass, EMAIL, {"login_obj": old_login})
    entry = flow.hass._runtime_test_entries[0]
    flow.config = {CONF_EMAIL: EMAIL, "reauth": True}
    flow._reuse_loaded_login = True

    with patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()):
        await flow.async_step_reauth(None)
    assert flow.login is old_login

    new_login = _login()
    flow._test_login = AsyncMock(return_value={"type": "create_entry"})
    with (
        patch(
            "custom_components.alexa_media.config_flow.calculate_uuid",
            new_callable=AsyncMock,
            return_value={"uuid": REGISTRATION_UUID},
        ),
        patch(
            "custom_components.alexa_media.config_flow.AlexaLogin",
            return_value=new_login,
        ) as login_factory,
    ):
        result = await flow.async_step_user_legacy(
            {
                CONF_EMAIL: "new@example.com",
                CONF_URL: URL,
                CONF_PASSWORD: PASSWORD,
                CONF_DEBUG: False,
            }
        )

    assert result == {"type": "create_entry"}
    assert flow.login is new_login
    assert login_factory.call_args.kwargs["email"] == "new@example.com"
    assert old_login.email == EMAIL
    registration_integration.assert_awaited_once_with(flow.hass, DOMAIN)


async def test_reauth_uses_total_seconds_for_login_age():
    """Reauth measures elapsed time with total_seconds rather than wrapping at 24h."""
    now = datetime(2026, 11, 22, 12, 0, 0)

    # A login 24h30s old has timedelta.seconds == 30, but total_seconds() == 86430 (>= 60).
    flow_old = _flow()
    flow_old.context = {"entry_id": "entry"}
    flow_old.hass.config_entries.async_get_entry.return_value = MagicMock(options={})
    flow_old.config = {CONF_EMAIL: EMAIL}
    old_login = _login()
    old_login.stats = {"login_timestamp": now - timedelta(days=1, seconds=30)}
    install_account(flow_old.hass, EMAIL, {"login_obj": old_login})
    flow_old.async_step_user_legacy = AsyncMock(return_value={"type": "create_entry"})

    with (
        patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()),
        patch("custom_components.alexa_media.config_flow.datetime") as mock_dt,
    ):
        mock_dt.datetime.now.return_value = now
        result = await flow_old.async_step_reauth(None)
    assert result == {"type": "create_entry"}
    flow_old.async_step_user_legacy.assert_awaited_once()
    flow_old.async_show_form.assert_not_called()

    # A login genuinely under 60 seconds old still falls back to manual login form.
    flow_recent = _flow()
    flow_recent.context = {"entry_id": "entry"}
    flow_recent.hass.config_entries.async_get_entry.return_value = MagicMock(options={})
    flow_recent.config = {CONF_EMAIL: EMAIL}
    recent_login = _login()
    recent_login.stats = {"login_timestamp": now - timedelta(seconds=30)}
    install_account(flow_recent.hass, EMAIL, {"login_obj": recent_login})
    flow_recent.async_step_user_legacy = AsyncMock(
        return_value={"type": "create_entry"}
    )

    with (
        patch("custom_components.alexa_media.config_flow.sleep", new=AsyncMock()),
        patch("custom_components.alexa_media.config_flow.datetime") as mock_dt,
    ):
        mock_dt.datetime.now.return_value = now
        result = await flow_recent.async_step_reauth(None)
    assert result["type"] == "form"
    assert result["step_id"] == "user"
    flow_recent.async_show_form.assert_called_once()
    flow_recent.async_step_user_legacy.assert_not_called()


@pytest.mark.asyncio
async def test_reauth_prefills_effective_options_into_form():
    """Reauth shows values stored in entry.options instead of stale data."""
    flow = _flow()
    flow.context = {"entry_id": "entry"}
    entry = MagicMock()
    entry.options = {CONF_DEBUG: True, CONF_SCAN_INTERVAL: 30}
    entry.data = {CONF_DEBUG: False, CONF_SCAN_INTERVAL: 90}
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.config = {CONF_EMAIL: EMAIL}
    login = _login()
    login.stats = {"login_timestamp": datetime.now()}
    flow.login = login

    result = await flow.async_step_reauth(None)

    assert result["type"] == "form"
    assert flow.config[CONF_DEBUG] is True
    assert flow.config[CONF_SCAN_INTERVAL] == 30


@pytest.mark.asyncio
async def test_reauth_reconciles_options_and_removed_keys():
    """Reauth moves effective values to options and drops removed keys."""
    flow = _flow()
    flow.login = _login({"login_successful": True})
    existing = MagicMock()
    existing.entry_id = "entry"
    existing.data = {
        CONF_EMAIL: EMAIL,
        CONF_DEBUG: False,
        CONF_SCAN_INTERVAL: 45,
        "legacy": "keep",
    }
    existing.options = {"remove_me": "x", CONF_PUBLIC_URL: "http://old/"}
    flow.reauth_entry = existing
    flow.config = {CONF_EMAIL: EMAIL, CONF_DEBUG: True}
    flow.explicitly_removed = {"remove_me"}
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock()
    flow.hass.bus.async_fire = MagicMock()

    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        result = await flow._test_login()

    assert result == {"type": "abort"}
    flow.async_abort.assert_called_with(reason="reauth_successful")
    update = flow.hass.config_entries.async_update_entry.call_args
    data = update.kwargs["data"]
    options = update.kwargs["options"]
    assert "remove_me" not in data
    assert "remove_me" not in options
    assert data["legacy"] == "keep"
    assert CONF_DEBUG not in data
    assert CONF_SCAN_INTERVAL not in data
    assert options[CONF_DEBUG] is True
    assert options[CONF_SCAN_INTERVAL] == 45


@pytest.mark.asyncio
async def test_options_flow_normalizes_public_url_and_device_lists():
    """The options flow normalizes the public URL and device filters."""
    entry = MagicMock()
    entry.entry_id = "entry"
    entry.options = {}
    entry.data = {CONF_EMAIL: EMAIL, CONF_QUEUE_DELAY: 4.0}
    flow = OptionsFlowHandler(entry)
    flow.hass = MagicMock()
    flow.handler = entry.entry_id
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow._config_entry = entry
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})

    result = await flow.async_step_init(
        {
            CONF_PUBLIC_URL: "http://ha",
            CONF_INCLUDE_DEVICES: " kitchen ",
            CONF_EXCLUDE_DEVICES: " garage ",
        }
    )

    assert result == {"type": "create_entry"}
    data = flow.async_create_entry.call_args.kwargs["data"]
    assert data[CONF_PUBLIC_URL] == "http://ha/"
    assert data[CONF_QUEUE_DELAY] == 4.0
    assert data[CONF_INCLUDE_DEVICES] == "kitchen"
    assert data[CONF_EXCLUDE_DEVICES] == "garage"


@pytest.mark.asyncio
async def test_reload_closes_the_displaced_login_when_setup_fails():
    """A successful unload releases the old login even if setup then fails."""
    flow = _flow()
    displaced = _login()
    flow._displaced_login = displaced
    flow.login = _login()
    entry = MagicMock(
        entry_id="entry",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
    )
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)

    assert await flow._reload_after_reauth(entry) is False

    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")
    displaced.close.assert_awaited_once()
    assert flow._displaced_login is None


@pytest.mark.asyncio
async def test_reload_keeps_the_displaced_login_when_unload_fails():
    """A failed unload keeps using the displaced login, so it stays open."""
    flow = _flow()
    displaced = _login()
    flow._displaced_login = displaced
    flow.login = _login()
    entry = MagicMock(
        entry_id="entry",
        state=config_entries.ConfigEntryState.FAILED_UNLOAD,
    )
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)

    assert await flow._reload_after_reauth(entry) is False

    displaced.close.assert_not_awaited()
    assert flow._displaced_login is displaced

    # A later successful unload releases the login kept by the failed one.
    entry.state = config_entries.ConfigEntryState.SETUP_RETRY
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)

    assert await flow._reload_after_reauth(entry) is False

    displaced.close.assert_awaited_once()
    assert flow._displaced_login is None


@pytest.mark.asyncio
async def test_reload_closes_the_displaced_login_on_success():
    """A fully successful reload closes the displaced login once."""
    flow = _flow()
    displaced = _login()
    flow._displaced_login = displaced
    flow.login = _login()
    entry = MagicMock(
        entry_id="entry",
        state=config_entries.ConfigEntryState.LOADED,
    )
    flow.hass.config_entries.async_reload = AsyncMock(return_value=True)

    assert await flow._reload_after_reauth(entry) is True

    displaced.close.assert_awaited_once()
    assert flow._displaced_login is None


@pytest.mark.asyncio
async def test_reauth_closes_the_displaced_login_when_reload_setup_fails():
    """The reauth call site releases the old login when setup fails."""
    flow = _flow()
    flow.config = {CONF_EMAIL: EMAIL, CONF_URL: URL}
    flow.login = _login(status={"login_successful": True})
    displaced = _login()
    flow._displaced_login = displaced
    flow.hass.config_entries.async_entries = MagicMock(return_value=[])
    entry = MagicMock(
        entry_id="entry",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
        data={CONF_EMAIL: EMAIL, CONF_URL: URL},
        options={},
        unique_id=f"{EMAIL} - {URL}",
        runtime_data=None,
    )
    flow.async_set_unique_id = AsyncMock(return_value=entry)
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)
    flow.hass.bus.async_fire = MagicMock()

    with patch(
        "custom_components.alexa_media.config_flow.async_dismiss_persistent_notification"
    ):
        await flow._test_login()

    flow.hass.config_entries.async_reload.assert_awaited_once_with("entry")
    displaced.close.assert_awaited_once()
    flow.async_abort.assert_called_once_with(reason="reauth_successful")


@pytest.mark.asyncio
async def test_reload_keeps_the_displaced_login_loaded_by_older_home_assistant():
    """On HA 2025.2 a failed unload leaves the entry LOADED and still in use."""
    flow = _flow()
    displaced = _login()
    flow._displaced_login = displaced
    flow.login = _login()
    entry = MagicMock(
        entry_id="entry",
        state=config_entries.ConfigEntryState.LOADED,
    )
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)

    assert await flow._reload_after_reauth(entry) is False

    displaced.close.assert_not_awaited()
    assert flow._displaced_login is displaced
