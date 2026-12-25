"""
Helper functions for Alexa Media Player.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
import functools
import hashlib
import logging
from typing import Any, Callable, Optional, TypeVar, overload

from alexapy import AlexaAPI, AlexapyLoginCloseRequested, AlexapyLoginError, hide_email
from alexapy.alexalogin import AlexaLogin
from dictor import dictor
from homeassistant.const import CONF_EMAIL, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConditionErrorMessage
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.instance_id import async_get as async_get_instance_id
import wrapt

from .const import CONFIG_ENTRY_OPTION_KEYS, DATA_ALEXAMEDIA, EXCEPTION_TEMPLATE

_LOGGER = logging.getLogger(__name__)
ArgType = TypeVar("ArgType")


def config_entry_option(config_entry, key: str, default: Any | None = None) -> Any:
    """Return an option, preferring ConfigEntry.options over legacy data."""
    if key in config_entry.options:
        return config_entry.options[key]
    return config_entry.data.get(key, default)


def entry_runtime_data(config_entry) -> Any | None:
    """Return the runtime data stored on a config entry, if any."""
    return getattr(config_entry, "runtime_data", None)


def iter_account_records(hass: HomeAssistant) -> list[tuple[Any, str, Any]]:
    """Return ``(config_entry, email, runtime_data)`` for every loaded entry."""
    records: list[tuple[Any, str, Any]] = []
    config_entries = getattr(hass, "config_entries", None)
    if config_entries is None:
        return records
    for entry in config_entries.async_entries(DATA_ALEXAMEDIA):
        runtime_data = entry_runtime_data(entry)
        if runtime_data is None:
            continue
        email = getattr(runtime_data, "email", None) or entry.data.get(CONF_EMAIL)
        if email:
            records.append((entry, email, runtime_data))
    return records


def iter_accounts(hass: HomeAssistant) -> list[tuple[str, Any]]:
    """Yield ``(email, runtime_data)`` for every loaded config entry."""
    return [
        (email, runtime_data)
        for _entry, email, runtime_data in iter_account_records(hass)
    ]


def iter_account_runtime_data(hass: HomeAssistant) -> list[Any]:
    """Return the runtime data for every config entry, without the email."""
    return [runtime_data for _, runtime_data in iter_accounts(hass)]


def get_account_for_entry(config_entry) -> Any:
    """Return the runtime data owned by a config entry."""
    runtime_data = entry_runtime_data(config_entry)
    if runtime_data is None:
        raise KeyError(config_entry.entry_id)
    return runtime_data


def get_account_for_entry_or_email(
    hass: HomeAssistant,
    config_entry,
    email: str | None = None,
    url: str | None = None,
) -> Any:
    """Return an entry's runtime data, falling back to its email/URL."""
    runtime_data = entry_runtime_data(config_entry)
    if runtime_data is not None and (
        runtime_data.get("config_entry") is config_entry
        if isinstance(runtime_data, dict)
        else getattr(runtime_data, "config_entry", None) is config_entry
    ):
        return runtime_data
    email = email or config_entry.data.get(CONF_EMAIL)
    url = url or config_entry.data.get(CONF_URL)
    return get_account(hass, email, url)


def _account_url(runtime_data: Any, entry) -> str:
    """Return the Amazon URL a runtime record belongs to."""
    if isinstance(runtime_data, dict):
        login = runtime_data.get("login_obj")
        url = (
            getattr(login, "url", "")
            or runtime_data.get(CONF_URL, "")
            or entry.data.get(CONF_URL, "")
        )
        return str(url) if isinstance(url, str) else ""
    url = getattr(runtime_data, "url", "") or entry.data.get(CONF_URL, "")
    return str(url) if isinstance(url, str) else ""


def last_called_target_key(
    email: str,
    entity_name: str,
    url: str | None = None,
    *,
    entry_id: str | None = None,
    duplicate: bool = False,
) -> str:
    """Return the notify target that points at an account's last-called Echo."""
    if duplicate:
        host = ""
        if isinstance(url, str) and url:
            host = url.replace("https://", "").replace("http://", "").split("/")[0]
        suffix = f"_{email}_{host or entry_id}" if (host or entry_id) else f"_{email}"
    elif entity_name and entity_name[-1:].isdigit():
        suffix = f"_{email}"
    else:
        suffix = ""
    return f"last_called{suffix}"


def get_account(hass: HomeAssistant, email: str, url: str | None = None) -> Any:
    """Return the runtime data for an account email and optional URL.

    An email alone can match entries for several Amazon marketplaces. Callers
    that hold a login or a config entry should pass the URL so the lookup is
    unambiguous. Raises ``KeyError`` when the account is not loaded or the
    email is ambiguous.
    """
    matches = [
        (entry, runtime_data)
        for entry, account_email, runtime_data in iter_account_records(hass)
        if account_email == email
    ]
    if isinstance(url, str) and url:
        matches = [
            (entry, runtime_data)
            for entry, runtime_data in matches
            if _account_url(runtime_data, entry) == url
        ]
    if len(matches) == 1:
        return matches[0][1]
    if len(matches) > 1:
        raise KeyError(f"{email} is ambiguous; pass the account URL")
    raise KeyError(email)


def get_account_or_none(
    hass: HomeAssistant, email: str, url: str | None = None
) -> Any | None:
    """Return the runtime data for an account email, or ``None``."""
    try:
        return get_account(hass, email, url)
    except KeyError:
        return None


def config_entry_config(config_entry) -> dict[str, Any]:
    """Combine credentials and effective settings for legacy platform setup."""
    return {
        **config_entry.data,
        **{
            key: config_entry.options[key]
            for key in CONFIG_ENTRY_OPTION_KEYS
            if key in config_entry.options
        },
    }


def _norm_filter_token(value: Any) -> str | None:
    """Normalize a single filter token for reliable matching."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return s.casefold()


def _coerce_filter(value: Any) -> set[str]:
    """Coerce include/exclude filter input into a normalized set[str].

    Accepts:
    - None / empty -> empty set
    - comma-separated str -> split on commas
    - list/set/tuple -> per-item normalization
    - anything else -> single token (best effort)
    """
    if not value:
        return set()

    # Legacy/back-compat: allow comma-separated string
    if isinstance(value, str):
        out = set()
        for part in value.split(","):
            token = _norm_filter_token(part)
            if token:
                out.add(token)
        return out

    if isinstance(value, (list, set, tuple)):
        out = set()
        for v in value:
            token = _norm_filter_token(v)
            if token:
                out.add(token)
        return out

    token = _norm_filter_token(value)
    return {token} if token else set()


async def add_devices(
    account: str,
    devices: list[Entity],
    add_devices_callback: Callable[[list[Entity], bool], None],
    include_filter: str | list[str] | set[str] | tuple[str, ...] | None = None,
    exclude_filter: str | list[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Add devices using add_devices_callback."""
    include_filter_set = _coerce_filter(include_filter)
    exclude_filter_set = _coerce_filter(exclude_filter)
    if include_filter_set:
        _LOGGER.debug(
            "%s: include_filter_set: %s",
            account,
            include_filter_set,
        )
    if exclude_filter_set:
        _LOGGER.debug(
            "%s: exclude_filter_set: %s",
            account,
            exclude_filter_set,
        )

    def _device_name(dev: Entity) -> str | None:
        """Best-effort name before entity_id is assigned.

        For AMP switches, reconstruct the legacy "<device> <suffix> switch"
        name only if those attributes were explicitly set.
        """

        # First prefer explicitly set name attributes (works for tests + most entities)
        name = (
            getattr(dev, "name", None)
            or getattr(dev, "_attr_name", None)
            or getattr(dev, "_name", None)
            or getattr(dev, "_device_name", None)
            or getattr(dev, "_friendly_name", None)
        )
        if name:
            return name

        # Only attempt switch reconstruction if attributes were explicitly defined
        # (avoids MagicMock auto-attribute trap in tests)
        dev_dict = getattr(dev, "__dict__", {})

        client = dev_dict.get("_client")
        suffix = dev_dict.get("_unique_id_suffix")

        if client and suffix:
            client_dict = getattr(client, "__dict__", {})
            base = (
                client_dict.get("name")
                or client_dict.get("_attr_name")
                or client_dict.get("_name")
                or client_dict.get("_device_name")
            )
            if base:
                return f"{base} {suffix} switch"

        return None

    def _device_label(dev: Entity) -> str:
        """Return a compact, stable identifier for logging."""
        name = _device_name(dev)
        entity_id = getattr(dev, "entity_id", None)  # often not set yet
        dev_type = type(dev).__name__

        if name and entity_id:
            return f"{name} ({dev_type}, {entity_id})"
        if name:
            return f"{name} ({dev_type})"
        return f"<unnamed> ({dev_type})"

    def _devices_preview(devs: list[Entity]) -> str:
        max_items = 8
        labels = [_device_label(d) for d in devs[:max_items]]
        suffix = f" …(+{len(devs) - max_items} more)" if len(devs) > max_items else ""
        return ", ".join(labels) + suffix

    def _parent_echo_name(dev: Entity) -> str | None:
        """Return the normalized name of the Echo a child switch belongs to."""
        name = getattr(getattr(dev, "_client", None), "_device_name", None)
        if not isinstance(name, str):
            return None
        return _norm_filter_token(name)

    def _filter_devices(
        devs: list[Entity],
        include_set: set[str],
        exclude_set: set[str],
    ) -> list[Entity]:
        selected: list[Entity] = []

        include_mode = bool(include_set)

        for dev in devs:
            dev_name = _norm_filter_token(_device_name(dev))

            # INCLUDE MODE: only include explicitly listed names. An included
            # Echo also keeps the child switches that belong to it.
            if include_mode:
                parent_name = _parent_echo_name(dev)
                if not (
                    (dev_name and dev_name in include_set)
                    or (parent_name and parent_name in include_set)
                ):
                    if not dev_name:
                        _LOGGER.debug(
                            "%s: Not including device (no name yet): %s",
                            account,
                            _device_label(dev),
                        )
                    else:
                        _LOGGER.debug(
                            "%s: Not including device: %s (match key=%r)",
                            account,
                            _device_label(dev),
                            dev_name,
                        )
                    continue

            # EXCLUDE MODE: exclude listed names, even when they also match the
            # include list. An excluded Echo also excludes its child switches.
            if exclude_set:
                parent_name = _parent_echo_name(dev)
                if (dev_name and dev_name in exclude_set) or (
                    parent_name and parent_name in exclude_set
                ):
                    _LOGGER.debug(
                        "%s: Excluding device: %s (match key=%r)",
                        account,
                        _device_label(dev),
                        dev_name,
                    )
                    continue

            selected.append(dev)

        return selected

    devices = _filter_devices(devices, include_filter_set, exclude_filter_set)
    if not devices:
        return True

    _LOGGER.debug(
        "%s: Adding %d device(s): %s",
        account,
        len(devices),
        _devices_preview(devices),
    )

    try:
        add_devices_callback(devices, False)
    except ConditionErrorMessage as exception_:
        message: str = exception_.message
        if message.startswith("Entity id already exists"):
            _LOGGER.debug("%s: Device already added: %s", account, message)
        else:
            _LOGGER.debug(
                "%s: Unable to add %d device(s): %s",
                account,
                len(devices),
                message,
            )
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug(
            "%s: Unable to add %d device(s): %s",
            account,
            len(devices),
            EXCEPTION_TEMPLATE.format(type(ex).__name__, ex.args),
        )
    else:
        return True

    return False


def retry_async(
    limit: int = 5, delay: float = 1, catch_exceptions: bool = True
) -> Callable:
    """Wrap function with retry logic.

    The function will retry until true or the limit is reached. It will delay
    for the period of time specified exponentially increasing the delay.

    Parameters
    ----------
    limit : int
        The max number of retries.
    delay : float
        The delay in seconds between retries.
    catch_exceptions : bool
        Whether exceptions should be caught and treated as failures or thrown.

    Returns
    -------
    def
        Wrapped function.

    """

    def wrap(func) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args, **kwargs) -> Any:
            _LOGGER.debug(
                "%s.%s: Trying with limit %s delay %s catch_exceptions %s",
                func.__module__[func.__module__.find(".") + 1 :],
                func.__name__,
                limit,
                delay,
                catch_exceptions,
            )
            retries: int = 0
            result: bool = False
            next_try: int = 0
            while not result and retries < limit:
                if retries != 0:
                    next_try = delay * 2**retries
                    await asyncio.sleep(next_try)
                retries += 1
                try:
                    result = await func(*args, **kwargs)
                except Exception as ex:  # pylint: disable=broad-except
                    if not catch_exceptions:
                        raise
                    _LOGGER.debug(
                        "%s.%s: failure caught due to exception: %s",
                        func.__module__[func.__module__.find(".") + 1 :],
                        func.__name__,
                        EXCEPTION_TEMPLATE.format(type(ex).__name__, ex.args),
                    )
                _LOGGER.debug(
                    "%s.%s: Try: %s/%s after waiting %s seconds result: %s",
                    func.__module__[func.__module__.find(".") + 1 :],
                    func.__name__,
                    retries,
                    limit,
                    next_try,
                    result,
                )
            return result

        return wrapper

    return wrap


async def async_send_playback_mode(alexa_api: Any, command: str, value: bool) -> bool:
    """Send a shuffle/repeat command and return whether Alexa accepted it.

    AlexaPy's ``shuffle`` and ``repeat`` helpers return ``None`` both when the
    command succeeds and when Amazon rejects it with an HTTP error status.
    Send the same media command through ``_post_request``, which returns a
    response on success and ``None`` for HTTP 4xx/5xx responses. Authentication
    (401), rate-limit (429) and transport exceptions propagate to the caller.
    """
    mode = command.lower()
    if mode not in ("shuffle", "repeat"):
        return False
    device = getattr(alexa_api, "_device", None)
    serial = getattr(device, "device_serial_number", None)
    device_type = getattr(device, "_device_type", None)
    if not serial or not device_type:
        return False
    response = await alexa_api._post_request(
        "/api/np/command",
        data={
            "type": f"{'Shuffle' if mode == 'shuffle' else 'Repeat'}Command",
            mode: value,
        },
        query={
            "deviceSerialNumber": serial,
            "deviceType": device_type,
        },
    )
    if response is None:
        return False
    release = getattr(response, "release", None)
    if callable(release):
        release()
    return True


@wrapt.decorator
async def _catch_login_errors(func, instance, args, kwargs) -> Any:
    """Detect AlexapyLoginError and attempt relogin."""

    result = None
    if instance is None and args:
        instance = args[0]
    if hasattr(instance, "check_login_changes"):
        # _LOGGER.debug(
        #     "%s checking for login changes", instance,
        # )
        instance.check_login_changes()
    try:
        result = await func(*args, **kwargs)
    except AlexapyLoginCloseRequested:
        _LOGGER.debug(
            "%s.%s: Ignoring attempt to access Alexa after HA shutdown",
            func.__module__[func.__module__.find(".") + 1 :],
            func.__name__,
        )
        return None
    except AlexapyLoginError as ex:
        login = None
        email = None
        all_args = list(args) + list(kwargs.values())
        # _LOGGER.debug("Func %s instance %s %s %s", func, instance, args, kwargs)
        if instance:
            if hasattr(instance, "_login"):
                login = instance._login  # pylint: disable=protected-access
                hass = instance.hass
        else:
            for arg in all_args:
                _LOGGER.debug("Checking %s", arg)

                if isinstance(arg, AlexaLogin):
                    login = arg
                    break
                if hasattr(arg, "_login"):
                    login = arg._login  # pylint: disable=protected-access
                    hass = arg.hass
                    break

        if login:
            # Try to re-login
            email = login.email
            if await login.test_loggedin():
                _LOGGER.info(
                    "%s.%s: Successful re-login after a login error for %s",
                    func.__module__[func.__module__.find(".") + 1 :],
                    func.__name__,
                    hide_email(email),
                )
                return None
            _LOGGER.debug(
                "%s.%s: detected bad login for %s: %s",
                func.__module__[func.__module__.find(".") + 1 :],
                func.__name__,
                hide_email(email),
                EXCEPTION_TEMPLATE.format(type(ex).__name__, ex.args),
            )
        try:
            hass
        except NameError:
            hass = None
        report_relogin_required(hass, login, email)
        return None
    return result


def report_relogin_required(hass, login, email, *, require_status: bool = True) -> bool:
    """Send message for relogin required."""
    if not (hass and login and email):
        return False
    if require_status and not getattr(login, "status", None):
        return False
    stats = getattr(login, "stats", {})
    _LOGGER.debug(
        "Reporting need to relogin to %s with %s stats: %s",
        login.url,
        hide_email(email),
        stats,
    )
    hass.bus.async_fire(
        "alexa_media_relogin_required",
        event_data={
            "email": hide_email(email),
            "url": login.url,
            "stats": stats,
        },
    )
    return True


async def async_recover_login(hass, login) -> bool:
    """Return whether the login still works after a read failed on login.

    AlexaPy marks the login failed when Amazon answers a read with 401 or its
    sign-in page, and polling pauses until that is resolved. Testing the login
    restores it if it still works; if not, a relogin is requested. Reads that
    fail together share one test and request one relogin, and a login that
    reauthentication replaced is left alone.

    AlexaPy also returns False when the network fails during the test, so that
    can't be told from a lost login. It is reported too: nothing polls while
    the login is marked failed, so staying quiet would stop all updates.
    """
    account = get_account_or_none(hass, login.email, login.url)
    if (
        account is None
        or account.get("login_obj") is not login
        or account.get("login_in_progress")
    ):
        return False
    running = account.get("failed_login_test")
    if running is not None and running[0] is login:
        return await asyncio.shield(running[1])
    running = (login, asyncio.get_running_loop().create_future())
    account["failed_login_test"] = running
    recovered = False
    try:
        recovered = await _async_test_failed_login(hass, account, login)
    finally:
        if account.get("failed_login_test") is running:
            account.pop("failed_login_test")
        running[1].set_result(recovered)
    return recovered


async def _async_test_failed_login(hass, account, login) -> bool:
    """Test the login and request a relogin if it's lost."""
    was_failed = not login.status.get("login_successful")
    for _attempt in range(2):
        logged_in = False
        try:
            logged_in = bool(await login.test_loggedin())
        except Exception as ex:  # pylint: disable=broad-except
            # AlexaPy does not wrap every failure; see async_recover_login.
            _LOGGER.debug(
                "%s: Unable to test the login: %s", hide_email(login.email), ex
            )
        if account.get("login_obj") is not login or account.get("login_in_progress"):
            # A relogin that started meanwhile replaced the session being tested.
            return False
        if login.status.get("login_successful") and (logged_in or was_failed):
            return True  # The test or a finished relogin restored the login.
        if not logged_in:
            break
        # The login passed, but another read marked it failed before the test
        # returned. Nothing polls in that state, so test it once more.
    report_relogin_required(hass, login, login.email, require_status=False)
    return False


def _existing_serials(hass, login_obj) -> list:
    """Retrieve existing serial numbers for a given login object."""
    email: str = login_obj.email
    account = get_account_or_none(hass, email, getattr(login_obj, "url", None))
    if account is not None:
        existing_serials = list(account["entities"]["media_player"].keys())
        device_data = account.get("devices", {}).get("media_player", {})
        for serial in existing_serials[:]:
            device = device_data.get(serial, {})
            if "appDeviceList" in device and device["appDeviceList"]:
                apps = [
                    x["serialNumber"]
                    for x in device["appDeviceList"]
                    if "serialNumber" in x
                ]
                existing_serials.extend(apps)
    else:
        _LOGGER.warning(
            "No accounts data found for %s. Skipping serials retrieval.", email
        )
        existing_serials = []
    return existing_serials


async def calculate_uuid(hass, email: str, url: str) -> dict:
    """Return uuid and index of email/url.

    Args
        hass (bool): Hass entity
        url (str): url for account
        email (str): email for account

    Returns
        dict: dictionary with uuid and index

    """
    result = {}
    return_index = 0
    if hass.config_entries.async_entries(DATA_ALEXAMEDIA):
        for index, entry in enumerate(
            hass.config_entries.async_entries(DATA_ALEXAMEDIA)
        ):
            if entry.data.get(CONF_EMAIL) == email and entry.data.get(CONF_URL) == url:
                return_index = index
                break
    uuid = await async_get_instance_id(hass)
    result["uuid"] = hex(
        int(uuid, 16)
        # increment uuid for second accounts
        + return_index
        # hash email/url in case HA uuid duplicated
        + int(
            hashlib.sha256((email.lower() + url.lower()).encode()).hexdigest(),
            16,  # nosec
        )
    )[-32:]
    result["index"] = return_index
    _LOGGER.debug("%s: Returning uuid %s", hide_email(email), result)
    return result


def alarm_just_dismissed(
    alarm: dict[str, Any],
    previous_status: Optional[str],
    previous_version: Optional[str],
) -> bool:
    """Given the previous state of an alarm, determine if it has just been dismissed."""

    if (
        previous_status not in ("SNOOZED", "ON")
        # The alarm had to be in a status that supported being dismissed
        or previous_version is None
        # The alarm was probably just created
        or not alarm
        # The alarm that was probably just deleted.
        or alarm.get("status") not in ("OFF", "ON")
        # A dismissed alarm is guaranteed to be turned off(one-off alarm) or left on(recurring alarm)
        or previous_version == alarm.get("version")
        # A dismissal always has a changed version.
        or int(alarm.get("version", "0")) > 1 + int(previous_version)
    ):
        # This is an absurd thing to check, but it solves many, many edge cases.
        # Experimentally, when an alarm is dismissed, the version always increases by 1
        # When an alarm is edited either via app or voice, its version always increases by 2+
        return False

    # It seems obvious that a check involving time should be necessary. It is not.
    # We know there was a change and that it wasn't an edit.
    # We also know the alarm's status rules out a snooze.
    # The only remaining possibility is that this alarm was just dismissed.
    return True


async def async_restart_device(
    login: AlexaLogin, device_type: str, serial: str
) -> bool:
    """Restart an Echo device through the Alexa device reboot endpoint.

    The reboot endpoint uses the OAuth access token instead of the web session
    cookies. ``get_authentication`` is used first because it goes through
    alexapy's token refresh path, so a stale token is renewed before we read it.
    """
    if not device_type or not serial:
        return False

    await AlexaAPI.get_authentication(login)
    access_token = login.access_token
    if not access_token:
        raise AlexapyLoginError("No access token available for device reboot")

    url = f"https://alexa.{login.url}/v1/alexa/device/reboot/{device_type}/{serial}"
    headers = {
        "authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json; charset=UTF-8",
        "User-Agent": "AlexaMediaPlayer",
    }
    payload = {"deviceSerialNumber": serial, "deviceType": device_type}

    async with login.session.post(
        url, json=payload, headers=headers, ssl=login._ssl
    ) as response:
        if 200 <= response.status < 300:
            return True
        if response.status in (401, 403):
            raise AlexapyLoginError(
                f"Device reboot authentication failed: HTTP {response.status}"
            )
        _LOGGER.debug(
            "%s: Device reboot for %s returned %s: %s",
            hide_email(login.email),
            serial,
            response.status,
            await response.text(),
        )
        return False


def is_http2_enabled(
    hass: HomeAssistant | None, login_email: str, url: str | None = None
) -> bool:
    """Whether HTTP2 push is enabled for the current account session"""
    if hass:
        account = get_account_or_none(hass, login_email, url)
        if account is not None:
            return bool(account.get("http2"))
    return False


@overload
def safe_get(
    data: Any,
    path_list: list[str | int] | None = None,
    checknone: bool = False,
    ignorecase: bool = False,
    pathsep: str = ".",
    search: Any = None,
    pretty: bool = False,
    rtype: str | None = None,
) -> Any | None: ...


@overload
def safe_get(
    data: Any, path_list: list[str | int] | None, default: ArgType, *args, **kwargs
) -> ArgType: ...


def safe_get(
    data: Any, path_list: list[str | int] | None = None, *args, **kwargs
) -> None | Any:
    """Safely get nested value using path segments with optional type checking.

    Args:
        data: Source data structure
        path_list: List of path segments (dots in segment names are auto-escaped)
        *args: Positional arguments passed to dictor (e.g., default value)
        **kwargs: Keyword arguments passed to dictor (checknone, ignorecase)

    Returns:
        The value at the specified path, or None if:
        - The path doesn't exist and no default is provided
        or default if:
        - A default is provided and the path doesn't exist
        - A default is provided and the retrieved value's type doesn't match the default's type

    Note:
        - Do not pass 'pathsep' in kwargs as the path is pre-built.
        - Type checking: When a default value is provided and a non-None value is retrieved,
          the result is validated against the default's type. If types don't match, default is returned.
          This prevents silent type errors from malformed data structures.

    Examples:
        >>> safe_get({"a": {"b": "value"}}, ["a", "b"])
        'value'

        >>> safe_get({"a": {"b": 123}}, ["a", "b"], "default")
        'default'  # Type mismatch: int vs str

        >>> safe_get({"a": {"b": "value"}}, ["a", "b"], "default")
        'value'  # Type matches
    """
    if not path_list:
        raise ValueError("path_list cannot be empty")

    if "pathsep" in kwargs:
        kwargs.pop("pathsep")  # Ignore pathsep since we build the path

    escaped_segments = (str(seg).replace(".", "\\.") for seg in path_list)
    path = ".".join(escaped_segments)
    default = args[0] if args else (kwargs.get("default") if kwargs else None)
    result = dictor(data, path, *args, **kwargs)
    if default is not None and result is not None:
        if not isinstance(result, type(default)):
            result = default
    return result
