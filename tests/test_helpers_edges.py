"""Edge-case tests for helper functions."""

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexapyLoginCloseRequested, AlexapyLoginError, hide_email
from homeassistant.const import CONF_EMAIL, CONF_URL
from homeassistant.exceptions import ConditionErrorMessage
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import helpers
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.helpers import (
    _account_url,
    _catch_login_errors,
    _coerce_filter,
    _norm_filter_token,
    add_devices,
    alarm_just_dismissed,
    async_recover_login,
    async_restart_device,
    config_entry_config,
    config_entry_option,
    get_account,
    get_account_for_entry,
    get_account_for_entry_or_email,
    iter_account_records,
    iter_account_runtime_data,
    iter_accounts,
    report_relogin_required,
    retry_async,
)

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"
DEVICE_TYPE = "A3S5BH2HU6VAYF"


class FakeConfigEntries:
    """Minimal config entry registry for runtime lookup tests."""

    def __init__(self, entries):
        self._entries = entries

    def async_entries(self, domain):
        """Return the installed entries for any domain."""
        return list(self._entries)


def _entry(entry_id, email, url, runtime_data):
    return SimpleNamespace(
        entry_id=entry_id,
        data={CONF_EMAIL: email, CONF_URL: url},
        options={},
        runtime_data=runtime_data,
    )


def test_config_entry_option_prefers_options_then_data_then_default():
    """Effective options read options before legacy data and defaults."""
    entry = SimpleNamespace(
        data={"email": EMAIL, "legacy": "data-value"},
        options={"legacy": "option-value", "debug": True},
    )
    assert config_entry_option(entry, "legacy") == "option-value"
    assert config_entry_option(entry, "email") == EMAIL
    assert config_entry_option(entry, "debug") is True
    assert config_entry_option(entry, "missing", "fallback") == "fallback"


def test_config_entry_config_merges_known_options_only():
    """config_entry_config combines credentials with known effective options."""
    entry = SimpleNamespace(
        data={"email": EMAIL, "password": "secret", "legacy": "keep"},  # nosec B105
        options={
            "debug": True,
            "include_devices": "Kitchen",
            "unknown_option": "ignored",
        },
    )
    config = config_entry_config(entry)
    assert config["email"] == EMAIL
    assert config["password"] == "secret"  # noqa: S105  # nosec B105
    assert config["legacy"] == "keep"
    assert config["debug"] is True
    assert config["include_devices"] == "Kitchen"
    assert "unknown_option" not in config


def test_iter_accounts_without_config_entries():
    """Missing config_entries returns no account records."""
    hass = SimpleNamespace(config_entries=None)
    assert iter_account_records(hass) == []
    assert iter_accounts(hass) == []
    assert iter_account_runtime_data(hass) == []


def test_get_account_for_entry_missing_runtime_data():
    """An entry with no runtime data raises KeyError keyed by entry id."""
    entry = SimpleNamespace(entry_id="entry-1", runtime_data=None)
    with pytest.raises(KeyError) as exc_info:
        get_account_for_entry(entry)
    assert exc_info.value.args == ("entry-1",)


def test_get_account_for_entry_or_email_falls_back_to_account_lookup():
    """A missing runtime record falls back to email/url lookup."""
    hass = MagicMock()
    runtime = install_account(hass, EMAIL, {"platform_value": 1}, url="amazon.com")

    entry = SimpleNamespace(
        entry_id="entry-2",
        data={CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"},
        options={},
        runtime_data=None,
    )
    assert get_account_for_entry_or_email(hass, entry) is runtime

    entry.data = {CONF_EMAIL: "other@example.com", CONF_URL: "amazon.co.uk"}
    assert (
        get_account_for_entry_or_email(hass, entry, email=EMAIL, url="amazon.com")
        is runtime
    )


def test_get_account_for_entry_or_email_uses_matching_dict_runtime():
    """A dict runtime record pointing at the entry is returned directly."""
    runtime = {"config_entry": MagicMock()}
    entry = SimpleNamespace(
        entry_id="entry-3",
        data={CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"},
        options={},
        runtime_data=runtime,
    )
    runtime["config_entry"] = entry
    hass = SimpleNamespace(config_entries=FakeConfigEntries([]))
    assert get_account_for_entry_or_email(hass, entry) is runtime


def test_account_url_dict_runtime_variants():
    """Dict runtime URLs prefer login, then runtime data, then entry data."""
    entry = SimpleNamespace(data={CONF_URL: "entry.example"})
    assert (
        _account_url({"login_obj": SimpleNamespace(url="login.example")}, entry)
        == "login.example"
    )
    assert _account_url({"url": "runtime.example"}, entry) == "runtime.example"
    assert _account_url({}, entry) == "entry.example"
    assert _account_url({"url": 42}, entry) == ""
    assert _account_url({"login_obj": SimpleNamespace(url=123)}, entry) == ""


def test_get_account_resolves_dict_runtime_records():
    """Dict runtime records are found by email and marketplace URL."""
    runtime = {"login_obj": SimpleNamespace(url="amazon.com")}
    entry = _entry("entry-dict", EMAIL, "amazon.com", runtime)
    hass = SimpleNamespace(config_entries=FakeConfigEntries([entry]))

    assert get_account(hass, EMAIL, "amazon.com") is runtime
    assert get_account(hass, EMAIL) is runtime
    with pytest.raises(KeyError):
        get_account(hass, EMAIL, "amazon.co.uk")
    with pytest.raises(KeyError):
        get_account(hass, "missing@example.com")


def test_norm_filter_token_edges():
    """None and blank tokens normalize to None; values are casefolded."""
    assert _norm_filter_token(None) is None
    assert _norm_filter_token("   ") is None
    assert _norm_filter_token("  Kitchen ") == "kitchen"
    assert _norm_filter_token(42) == "42"


def test_coerce_filter_variants():
    """Filters accept strings, iterables and scalar fallbacks."""
    assert _coerce_filter(None) == set()
    assert _coerce_filter("") == set()
    assert _coerce_filter("Kitchen, ,Living Room,kitchen") == {
        "kitchen",
        "living room",
    }
    assert _coerce_filter([" A ", None, "", 42]) == {"a", "42"}
    assert _coerce_filter(("B",)) == {"b"}
    assert _coerce_filter({"C"}) == {"c"}
    assert _coerce_filter(42) == {"42"}


class BareDevice:
    """Device without a name attribute, like an entity before naming."""

    entity_id = None


@pytest.mark.asyncio
async def test_add_devices_handles_unnamed_devices():
    """Unnamed devices are logged and added when no include filter exists."""
    device = BareDevice()
    callback = MagicMock()

    result = await add_devices("account", [device], callback)
    assert result is True
    callback.assert_called_once_with([device], False)


@pytest.mark.asyncio
async def test_include_filter_skips_unnamed_device():
    """Include mode logs and skips devices with no name yet."""
    device = BareDevice()
    callback = MagicMock()

    result = await add_devices(
        "account", [device], callback, include_filter=["Kitchen"]
    )
    assert result is True
    callback.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConditionErrorMessage("test", "Entity id already exists: media_player.x"),
        ConditionErrorMessage("test", "Some other condition failed"),
        RuntimeError("transport failed"),
    ],
)
async def test_add_devices_callback_failures_return_false(error):
    """Duplicate, condition and generic callback errors are handled safely."""
    device = SimpleNamespace(name="Kitchen", entity_id=None)
    callback = MagicMock(side_effect=error)

    assert await add_devices("account", [device], callback) is False
    callback.assert_called_once_with([device], False)


@pytest.mark.asyncio
async def test_retry_async_retries_with_exponential_delay():
    """Exceptions are caught and retried with exponentially growing delays."""
    calls = []

    @retry_async(limit=3, delay=1, catch_exceptions=True)
    async def flaky(value):
        calls.append(value)
        if len(calls) < 3:
            raise RuntimeError("transient")
        return True

    sleep = AsyncMock()
    with patch.object(helpers, "asyncio", SimpleNamespace(sleep=sleep)):
        assert await flaky("arg") is True

    assert flaky.__name__ == "flaky"
    assert calls == ["arg", "arg", "arg"]
    assert [call.args[0] for call in sleep.await_args_list] == [2, 4]


@pytest.mark.asyncio
async def test_retry_async_exhaustion_returns_false():
    """A failing result is retried until the limit and then returns False."""
    calls = []

    @retry_async(limit=2, delay=0, catch_exceptions=True)
    async def never_succeeds():
        calls.append(True)
        return False

    sleep = AsyncMock()
    with patch.object(helpers, "asyncio", SimpleNamespace(sleep=sleep)):
        assert await never_succeeds() is False

    assert len(calls) == 2
    assert [call.args[0] for call in sleep.await_args_list] == [0]


@pytest.mark.asyncio
async def test_retry_async_does_not_catch_when_disabled():
    """catch_exceptions=False re-raises immediately without retrying."""
    calls = []

    @retry_async(limit=3, delay=1, catch_exceptions=False)
    async def broken():
        calls.append(True)
        raise ValueError("do not retry")

    sleep = AsyncMock()
    with patch.object(helpers, "asyncio", SimpleNamespace(sleep=sleep)):
        with pytest.raises(ValueError, match="do not retry"):
            await broken()

    assert len(calls) == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_catch_login_errors_returns_result_and_checks_login_changes():
    """A normal call checks login changes and returns the wrapped result."""
    target = SimpleNamespace(check_login_changes=MagicMock())

    @_catch_login_errors
    async def call(obj, value):
        return value

    assert await call(target, 7) == 7
    target.check_login_changes.assert_called_once_with()


@pytest.mark.asyncio
async def test_catch_login_errors_ignores_shutdown_close_requests():
    """AlexapyLoginCloseRequested during HA shutdown returns None."""

    @_catch_login_errors
    async def after_shutdown():
        raise AlexapyLoginCloseRequested

    assert await after_shutdown() is None


class FakeLogin:
    """Login stand-in recognized by _catch_login_errors via patched type."""

    def __init__(self, email=EMAIL, logged_in=False):
        self.email = email
        self.url = "amazon.com"
        self.stats = {"api_calls": 0}
        self.status = {}
        self.test_loggedin = AsyncMock(return_value=logged_in)


@pytest.mark.asyncio
async def test_catch_login_errors_successful_relogin_returns_none():
    """A login error triggers relogin; success avoids reporting."""
    login = FakeLogin(logged_in=True)
    holder = SimpleNamespace(_login=login, hass=MagicMock())

    @_catch_login_errors
    async def operation(obj):
        raise AlexapyLoginError("session expired")

    with patch(
        "custom_components.alexa_media.helpers.report_relogin_required"
    ) as report:
        assert await operation(holder) is None

    login.test_loggedin.assert_awaited_once_with()
    report.assert_not_called()


@pytest.mark.asyncio
async def test_catch_login_errors_failed_relogin_reports_with_instance_hass():
    """A failed relogin reports with the instance's login and hass."""
    login = FakeLogin(logged_in=False)
    holder = SimpleNamespace(_login=login, hass=MagicMock())

    @_catch_login_errors
    async def operation(obj):
        raise AlexapyLoginError("session expired")

    with patch(
        "custom_components.alexa_media.helpers.report_relogin_required"
    ) as report:
        assert await operation(holder) is None

    login.test_loggedin.assert_awaited_once_with()
    report.assert_called_once_with(holder.hass, login, EMAIL)


@pytest.mark.asyncio
async def test_catch_login_errors_without_login_reports_empty_context():
    """An instance without a login reports no hass/login context."""

    @_catch_login_errors
    async def operation(obj):
        raise AlexapyLoginError("session expired")

    with patch(
        "custom_components.alexa_media.helpers.report_relogin_required"
    ) as report:
        assert await operation(42) is None

    report.assert_called_once_with(None, None, None)


@pytest.mark.asyncio
async def test_catch_login_errors_scans_kwargs_for_alexa_login():
    """When no instance is bound, kwargs are searched for an AlexaLogin."""
    login = FakeLogin(logged_in=False)

    @_catch_login_errors
    async def operation(login_obj=None):
        raise AlexapyLoginError("session expired")

    with (
        patch("custom_components.alexa_media.helpers.AlexaLogin", FakeLogin),
        patch(
            "custom_components.alexa_media.helpers.report_relogin_required"
        ) as report,
    ):
        assert await operation(login_obj=login) is None

    login.test_loggedin.assert_awaited_once_with()
    report.assert_called_once_with(None, login, EMAIL)


@pytest.mark.asyncio
async def test_catch_login_errors_scans_kwargs_for_object_with_login():
    """Keyword arguments exposing ``_login`` and ``hass`` are also found."""
    login = FakeLogin(logged_in=False)
    hass = MagicMock()
    holder = SimpleNamespace(_login=login, hass=hass)

    @_catch_login_errors
    async def operation(holder=None):
        raise AlexapyLoginError("session expired")

    with patch(
        "custom_components.alexa_media.helpers.report_relogin_required"
    ) as report:
        assert await operation(holder=holder) is None

    login.test_loggedin.assert_awaited_once_with()
    report.assert_called_once_with(hass, login, EMAIL)


def test_report_relogin_required_validates_context_and_fires_event():
    """Reporting requires hass, login and email and fires when all exist."""
    hass = MagicMock()
    login = MagicMock(url="amazon.com", stats={"api_calls": 2})
    login.status = {"login_successful": True}

    assert report_relogin_required(None, login, EMAIL) is False
    assert report_relogin_required(hass, None, EMAIL) is False
    assert report_relogin_required(hass, login, "") is False
    hass.bus.async_fire.assert_not_called()

    assert report_relogin_required(hass, login, EMAIL) is True
    hass.bus.async_fire.assert_called_once_with(
        "alexa_media_relogin_required",
        event_data={
            "email": hide_email(EMAIL),
            "url": "amazon.com",
            "stats": {"api_calls": 2},
        },
    )


async def _restore_login(login):
    """Pass a login test the way AlexaPy does."""
    login.status = {"login_successful": True}
    return True


@pytest.fixture
def failed_login():
    """Provide an account whose login failed, and the patched relogin report."""
    login = MagicMock(email=EMAIL, url="amazon.com")
    login.status = {"login_successful": False}
    login.test_loggedin = AsyncMock(return_value=False)
    login.restore = partial(_restore_login, login)
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": login})
    with patch(
        "custom_components.alexa_media.helpers.report_relogin_required"
    ) as report:
        yield hass, account, login, report


@pytest.mark.asyncio
@pytest.mark.parametrize("working", [False, True])
async def test_reads_that_fail_together_share_one_login_test(failed_login, working):
    """Concurrent failures get the same answer and request one relogin at most."""
    hass, account, login, report = failed_login
    release = asyncio.Event()

    async def _test_loggedin():
        await release.wait()
        return await login.restore() if working else False

    login.test_loggedin.side_effect = _test_loggedin
    reads = [asyncio.create_task(async_recover_login(hass, login)) for _ in range(3)]
    await asyncio.sleep(0)
    report.assert_not_called()
    release.set()
    assert await asyncio.wait_for(asyncio.gather(*reads), 1) == [working] * 3
    login.test_loggedin.assert_awaited_once_with()
    assert report.call_count == int(not working)

    # A later episode is tested and reported again.
    login.status = {"login_successful": False}
    login.test_loggedin.side_effect = None
    login.test_loggedin.return_value = False
    assert await async_recover_login(hass, login) is False
    assert login.test_loggedin.await_count == 2
    report.assert_called_with(hass, login, EMAIL, require_status=False)


@pytest.mark.asyncio
async def test_failed_login_is_not_reported_when_it_works_or_was_replaced(failed_login):
    """A working, replaced or already renewing login is not reported."""
    hass, account, login, report = failed_login
    login.test_loggedin.side_effect = login.restore
    assert await async_recover_login(hass, login) is True

    account["login_in_progress"] = True
    assert await async_recover_login(hass, login) is False
    account["login_in_progress"] = False
    login.test_loggedin.assert_awaited_once_with()

    async def _replaced_during_test():
        account["login_obj"] = MagicMock()
        return False

    login.test_loggedin.side_effect = _replaced_during_test
    assert await async_recover_login(hass, login) is False
    assert login.test_loggedin.await_count == 2
    await async_recover_login(hass, login)
    assert login.test_loggedin.await_count == 2
    await async_recover_login(hass, MagicMock(email="other@example.com"))
    report.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True])
async def test_relogin_during_the_login_test_is_not_requested_again(
    failed_login, finished
):
    """A relogin that replaces the tested session must not be repeated."""
    hass, account, login, report = failed_login
    login.status = {"login_successful": False}

    async def _relogin_meanwhile():
        await asyncio.sleep(0)  # Let the second read join this test.
        account["login_in_progress"] = not finished
        login.status = {"login_successful": finished}
        return False

    login.test_loggedin.side_effect = _relogin_meanwhile
    reads = (async_recover_login(hass, login) for _ in range(2))
    assert await asyncio.gather(*reads) == [finished] * 2
    login.test_loggedin.assert_awaited_once_with()
    report.assert_not_called()


@pytest.mark.asyncio
async def test_replacement_login_gets_its_own_test(failed_login):
    """A new login that fails does not wait for the test of the old one."""
    hass, account, old, report = failed_login
    release = asyncio.Event()

    async def _slow_test():
        await release.wait()
        return False

    old.test_loggedin.side_effect = _slow_test
    old_read = asyncio.create_task(async_recover_login(hass, old))
    await asyncio.sleep(0)
    new = MagicMock(email=EMAIL, url="amazon.com")
    new.status = {"login_successful": False}
    new.test_loggedin = AsyncMock(return_value=False)
    account["login_obj"] = new
    assert await asyncio.wait_for(async_recover_login(hass, new), 1) is False
    report.assert_called_once_with(hass, new, EMAIL, require_status=False)

    release.set()
    assert await old_read is False
    report.assert_called_once()
    assert "failed_login_test" not in account


@pytest.mark.asyncio
async def test_login_that_cannot_be_tested_requests_a_relogin(failed_login):
    """An error from the login test stays contained and counts as a lost login."""
    hass, _account, login, report = failed_login
    login.test_loggedin.side_effect = TimeoutError("network")
    assert await async_recover_login(hass, login) is False
    report.assert_called_once_with(hass, login, EMAIL, require_status=False)

    login.test_loggedin.side_effect = login.restore
    assert await async_recover_login(hass, login) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("second_test_holds", [True, False])
async def test_read_failing_as_the_login_test_ends_is_not_missed(
    failed_login, second_test_holds
):
    """A login marked failed while AlexaPy saves its cookies is tested again."""
    hass, _account, login, report = failed_login

    async def _marked_failed_again():
        await login.restore()
        held = second_test_holds and login.test_loggedin.await_count == 2
        login.status["login_successful"] = held
        return True

    login.test_loggedin.side_effect = _marked_failed_again
    assert await async_recover_login(hass, login) is second_test_holds
    assert login.test_loggedin.await_count == 2
    assert report.call_count == int(not second_test_holds)


@pytest.mark.parametrize(
    ("alarm", "previous_status", "previous_version", "expected"),
    [
        ({"status": "OFF", "version": "2"}, "ON", "1", True),
        ({"status": "ON", "version": "2"}, "SNOOZED", "1", True),
        ({"status": "OFF", "version": "2"}, "OFF", "1", False),
        ({"status": "OFF", "version": "2"}, "ON", None, False),
        ({}, "ON", "1", False),
        ({"status": "SNOOZED", "version": "2"}, "ON", "1", False),
        ({"status": "OFF", "version": "1"}, "ON", "1", False),
        ({"status": "OFF", "version": "4"}, "ON", "1", False),
    ],
)
def test_alarm_just_dismissed_edge_cases(
    alarm, previous_status, previous_version, expected
):
    """Only a single-version change from ON/SNOOZED to OFF/ON counts."""
    assert alarm_just_dismissed(alarm, previous_status, previous_version) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device_type", "serial"),
    [("", SERIAL), (DEVICE_TYPE, "")],
)
async def test_async_restart_device_rejects_missing_identifiers(device_type, serial):
    """Missing device type or serial returns False without any API call."""
    login = MagicMock()
    with patch(
        "custom_components.alexa_media.helpers.AlexaAPI.get_authentication",
        new_callable=AsyncMock,
    ) as get_auth:
        assert await async_restart_device(login, device_type, serial) is False

    get_auth.assert_not_awaited()
    login.session.post.assert_not_called()


@pytest.mark.asyncio
async def test_async_restart_device_requires_access_token():
    """A missing access token raises a login error after refreshing auth."""
    login = MagicMock()
    login.email = EMAIL
    login.url = "amazon.com"
    login.access_token = ""  # nosec B105

    with (
        patch(
            "custom_components.alexa_media.helpers.AlexaAPI.get_authentication",
            new_callable=AsyncMock,
        ) as get_auth,
        pytest.raises(AlexapyLoginError, match="No access token"),
    ):
        await async_restart_device(login, DEVICE_TYPE, SERIAL)

    get_auth.assert_awaited_once_with(login)
    login.session.post.assert_not_called()
