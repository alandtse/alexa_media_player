"""
Alexa Services.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
import datetime
from decimal import Decimal, InvalidOperation
import inspect
import logging
import math
import time
from typing import Any, Callable

from aiohttp import ClientError
from alexapy import AlexaAPI, AlexapyLoginError, hide_email, hide_serial
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyError,
    AlexapyTooManyRequestsError,
)
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.util import dt as dt_util, slugify
import voluptuous as vol

from .const import (
    ATTR_ALARM_ID,
    ATTR_APPLIANCE_IDS,
    ATTR_ARCHIVED,
    ATTR_CHILD,
    ATTR_DAYS,
    ATTR_EMAIL,
    ATTR_ENABLED,
    ATTR_ENDPOINT_ID,
    ATTR_ENTITY_ID,
    ATTR_GROUP_ID,
    ATTR_LIST_ID,
    ATTR_NAME,
    ATTR_NUM_ENTRIES,
    ATTR_TIME,
    ATTR_TIMER_ID,
    CONF_INCLUDE_ALEXA_LISTS,
    DEFAULT_INCLUDE_ALEXA_LISTS,
    DOMAIN,
    RECURRING_PATTERN_ISO_SET,
    SERVICE_AMAZON_KIDS_DISABLE,
    SERVICE_AMAZON_KIDS_ENABLE,
    SERVICE_ARCHIVE_LIST,
    SERVICE_CREATE_ALARM,
    SERVICE_CREATE_LIST,
    SERVICE_CREATE_SMART_HOME_GROUP,
    SERVICE_DELETE_ALARM,
    SERVICE_DELETE_LIST,
    SERVICE_DELETE_SMART_HOME_GROUP,
    SERVICE_DELETE_TIMER,
    SERVICE_DISABLE_ALARM,
    SERVICE_DISCOVER_SMART_HOME_DEVICES,
    SERVICE_ENABLE_ALARM,
    SERVICE_ENABLE_NETWORK_DISCOVERY,
    SERVICE_FORCE_LOGOUT,
    SERVICE_FORGET_SMART_HOME_DEVICE,
    SERVICE_GET_HISTORY_RECORDS,
    SERVICE_GET_LISTS,
    SERVICE_GET_SMART_HOME_GROUPS,
    SERVICE_RENAME_LIST,
    SERVICE_RENAME_SMART_HOME_DEVICE,
    SERVICE_RENAME_SMART_HOME_GROUP,
    SERVICE_REPEAT_LAST_MESSAGE,
    SERVICE_RESTORE_VOLUME,
    SERVICE_SET_SMART_HOME_DEVICE_ENABLED,
    SERVICE_SET_SMART_HOME_GROUP_MEMBERS,
    SERVICE_SKIP_NEXT_ALARM,
    SERVICE_UPDATE_LAST_CALLED,
)
from .helpers import (
    _catch_login_errors,
    async_recover_login,
    config_entry_option,
    get_account_or_none,
    iter_account_runtime_data,
    iter_accounts,
    report_relogin_required,
    safe_get,
)

_LOGGER = logging.getLogger(__name__)

# AlexaPy suppresses repeated notification reads independently of HA polling.
ALEXAPY_NOTIFICATION_COOLDOWN = 10
# Amazon turns an edited alarm on, so a disabled one must not ring before it is
# off again: one edit and two attempts to disable it fit in the lead time.
DISABLED_ALARM_LEAD = datetime.timedelta(minutes=5)
ALARM_REQUEST_TIMEOUT = 60

# AlexaPy raises these when an entry of a response is not what it expects, such
# as null instead of a smart-home group.
MALFORMED_RESPONSE_ERRORS = (AttributeError, TypeError)


class _AmbiguousNotificationWrite(HomeAssistantError):
    """Amazon may have applied a notification change despite a lost response."""


FORCE_LOGOUT_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_EMAIL, default=[]): vol.All(cv.ensure_list, [cv.string])}
)
LAST_CALL_UPDATE_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_EMAIL, default=[]): vol.All(cv.ensure_list, [cv.string])}
)
RESTORE_VOLUME_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id})

GET_HISTORY_RECORDS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Optional(ATTR_NUM_ENTRIES, default=5): cv.positive_int,
    }
)

ENABLE_NETWORK_DISCOVERY_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_EMAIL, default=[]): vol.All(
            cv.ensure_list,
            [cv.string],
        ),
    }
)

AMAZON_KIDS_ENABLE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_CHILD): cv.string,
    }
)
AMAZON_KIDS_DISABLE_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id})
REPEAT_LAST_MESSAGE_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids})

ALARM_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ALARM_DAY_PRESETS = {
    "weekdays": ("mon", "tue", "wed", "thu", "fri"),
    "weekends": ("sat", "sun"),
    "everyday": ALARM_DAYS,
}
ALARM_DATE_PRESETS = ("today", "tomorrow")
ALARM_DAY_OPTIONS = (*ALARM_DAYS, *ALARM_DAY_PRESETS, *ALARM_DATE_PRESETS)
MUSIC_ALARM_TYPES = ("default", "music")
ATTR_SMART_ALARM_WINDOW = "smart_alarm_window"
ATTR_WAKE_UP_LIGHTS = "wake_up_lights"
# The Alexa app offers a 10 to 60 minute wake-up window in 5 minute steps.
SMART_ALARM_WINDOW_MIN = 10
SMART_ALARM_WINDOW_MAX = 60
SMART_ALARM_WINDOW_STEP = 5


def _smart_alarm_window_range_error() -> vol.Invalid:
    return vol.Invalid(
        f"smart_alarm_window must be between {SMART_ALARM_WINDOW_MIN} and "
        f"{SMART_ALARM_WINDOW_MAX} minutes"
    )


def _smart_alarm_window(value: Any) -> int:
    if isinstance(value, str):
        # Parse strings exactly: float("45.000000000000001") is 45.0 and
        # float("9.9999999999999999") is 10.0, which would wrongly pass the
        # whole-number and range checks below.
        try:
            number = Decimal(value)
        except InvalidOperation as err:
            raise vol.Invalid("smart_alarm_window must be a number") from err
        if not number.is_finite():
            raise vol.Invalid("smart_alarm_window must be a number")
        if not SMART_ALARM_WINDOW_MIN <= number <= SMART_ALARM_WINDOW_MAX:
            raise _smart_alarm_window_range_error()
        if number != number.to_integral_value():
            raise vol.Invalid("smart_alarm_window must be a whole number of minutes")
        minutes = int(number)
    else:
        # Coerce through float so 45.5 is rejected instead of truncated to 45.
        # vol.Coerce only catches ValueError/TypeError; an int too large for a
        # float (e.g. 10**400) raises OverflowError, so report it as invalid.
        try:
            number = vol.All(
                vol.Coerce(float),
                vol.Range(SMART_ALARM_WINDOW_MIN, SMART_ALARM_WINDOW_MAX),
            )(value)
        except OverflowError as err:
            raise _smart_alarm_window_range_error() from err
        if not number.is_integer():
            raise vol.Invalid("smart_alarm_window must be a whole number of minutes")
        minutes = int(number)
    if minutes % SMART_ALARM_WINDOW_STEP:
        raise vol.Invalid(
            f"smart_alarm_window must be a multiple of {SMART_ALARM_WINDOW_STEP}"
        )
    return minutes


def alarm_extensions(
    smart_alarm_window: int | None, wake_up_lights: bool | None
) -> list[dict[str, Any]]:
    """Build the alarm extensions the Alexa app sends (issue #3691)."""
    extensions: list[dict[str, Any]] = []
    if wake_up_lights is not None:
        extensions.append(
            {
                "name": "WAKE_UP_LIGHTS",
                "enablement": "ENABLED" if wake_up_lights else "DISABLED",
            }
        )
    if smart_alarm_window is not None:
        extensions.append(
            {
                "name": "SMART_SLEEP_ALARM",
                "enablement": "ENABLED",
                "properties": {"wakeWindowInMinutes": smart_alarm_window},
            }
        )
    return extensions


def _alexapy_sends_alarm_extensions() -> bool:
    try:
        parameters = inspect.signature(AlexaAPI.create_alarm).parameters
    except (TypeError, ValueError):
        return False
    return "extensions" in parameters


LIST_ALARMS_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id})


def local_alarm_time(value):
    """Alarm times are wall clock values in the Echo timezone."""
    clock = cv.time(value)
    if clock.tzinfo is not None:
        raise vol.Invalid("Use a local alarm time without a timezone")
    return clock.replace(microsecond=0)


UPDATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Optional("sound_id"): vol.All(cv.string, vol.Strip, vol.Length(min=1)),
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_ALARM_ID): cv.string,
        vol.Required(ATTR_TIME): local_alarm_time,
        vol.Optional(ATTR_DAYS): vol.Maybe(
            vol.All(cv.ensure_list, [vol.In(ALARM_DAY_OPTIONS)])
        ),
    }
)
CREATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Optional("sound_id"): vol.All(cv.string, vol.Strip, vol.Length(min=1)),
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_TIME): cv.time,
        vol.Optional(ATTR_DAYS, default=[]): vol.All(
            cv.ensure_list, [vol.In(ALARM_DAY_OPTIONS)]
        ),
        vol.Optional("alarm_type", default="default"): vol.In(MUSIC_ALARM_TYPES),
        vol.Optional("music_provider"): cv.string,
        vol.Optional("music_entity"): cv.string,
        vol.Optional(ATTR_SMART_ALARM_WINDOW): _smart_alarm_window,
        vol.Optional(ATTR_WAKE_UP_LIGHTS): cv.boolean,
    }
)
ALARM_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_ALARM_ID): cv.string,
    }
)

DELETE_TIMER_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_TIMER_ID): cv.string,
    }
)

# Smart-home services change the Alexa account, so each call targets one account.
SMART_HOME_SCHEMA = vol.Schema({vol.Optional(ATTR_EMAIL): cv.string})
NON_EMPTY_STRING = vol.All(cv.string, vol.Strip, vol.Length(min=1))
APPLIANCE_IDS = vol.All(cv.ensure_list, [NON_EMPTY_STRING])
CREATE_SMART_HOME_GROUP_SCHEMA = SMART_HOME_SCHEMA.extend(
    {
        vol.Required(ATTR_NAME): NON_EMPTY_STRING,
        vol.Optional(ATTR_APPLIANCE_IDS, default=[]): APPLIANCE_IDS,
    }
)
RENAME_SMART_HOME_GROUP_SCHEMA = SMART_HOME_SCHEMA.extend(
    {
        vol.Required(ATTR_GROUP_ID): NON_EMPTY_STRING,
        vol.Required(ATTR_NAME): NON_EMPTY_STRING,
    }
)
SET_SMART_HOME_GROUP_MEMBERS_SCHEMA = SMART_HOME_SCHEMA.extend(
    {
        vol.Required(ATTR_GROUP_ID): NON_EMPTY_STRING,
        vol.Required(ATTR_APPLIANCE_IDS): APPLIANCE_IDS,
    }
)
SMART_HOME_GROUP_SCHEMA = SMART_HOME_SCHEMA.extend(
    {vol.Required(ATTR_GROUP_ID): NON_EMPTY_STRING}
)
RENAME_SMART_HOME_DEVICE_SCHEMA = SMART_HOME_SCHEMA.extend(
    {
        vol.Required(ATTR_ENDPOINT_ID): NON_EMPTY_STRING,
        vol.Required(ATTR_NAME): NON_EMPTY_STRING,
    }
)
SET_SMART_HOME_DEVICE_ENABLED_SCHEMA = SMART_HOME_SCHEMA.extend(
    {
        vol.Required(ATTR_ENDPOINT_ID): NON_EMPTY_STRING,
        vol.Required(ATTR_ENABLED): cv.boolean,
    }
)
SMART_HOME_DEVICE_SCHEMA = SMART_HOME_SCHEMA.extend(
    {vol.Required(ATTR_ENDPOINT_ID): NON_EMPTY_STRING}
)

# List services change one Alexa list: either the list of a to-do entity of
# this integration, or a list by its ID (from get_lists), which also reaches
# archived lists that have no entity.
LIST_TARGET_MESSAGE = "set either entity_id or list_id"
CREATE_LIST_SCHEMA = SMART_HOME_SCHEMA.extend(
    {vol.Required(ATTR_NAME): NON_EMPTY_STRING}
)
LIST_TARGET = SMART_HOME_SCHEMA.extend(
    {
        vol.Exclusive(ATTR_ENTITY_ID, "list", msg=LIST_TARGET_MESSAGE): cv.entity_id,
        vol.Exclusive(ATTR_LIST_ID, "list", msg=LIST_TARGET_MESSAGE): NON_EMPTY_STRING,
    }
)
HAS_LIST_TARGET = cv.has_at_least_one_key(ATTR_ENTITY_ID, ATTR_LIST_ID)
LIST_SCHEMA = vol.All(LIST_TARGET, HAS_LIST_TARGET)
RENAME_LIST_SCHEMA = vol.All(
    LIST_TARGET.extend({vol.Required(ATTR_NAME): NON_EMPTY_STRING}), HAS_LIST_TARGET
)
ARCHIVE_LIST_SCHEMA = vol.All(
    LIST_TARGET.extend({vol.Optional(ATTR_ARCHIVED, default=True): cv.boolean}),
    HAS_LIST_TARGET,
)
# Alexa does not let the built-in shopping and to-do lists be renamed,
# archived or deleted.
BUILT_IN_LIST_TYPES = frozenset({"SHOP", "TODO"})


def alarm_days(alarm: dict[str, Any]) -> list[str]:
    """Return the days an alarm repeats on, empty if it doesn't repeat."""
    # recurringPattern only names the first day when an alarm repeats on a few.
    week_days = safe_get(alarm, ["rRuleData", "byWeekDays"])
    if week_days:
        return [day for day in ALARM_DAYS if day[:2].upper() in week_days]
    iso_days = RECURRING_PATTERN_ISO_SET.get(alarm.get("recurringPattern")) or ()
    return [day for iso, day in enumerate(ALARM_DAYS, 1) if iso in iso_days]


def _validate_local_alarm_time(
    when: datetime.datetime, time_zone: datetime.tzinfo | None
) -> None:
    """Reject nonexistent and ambiguous Echo-local DST times.

    Alexa's alarm API receives local timestamps without an offset or fold.
    Explicitly reject times we cannot represent unambiguously.
    """
    if time_zone is None:
        return
    valid_offsets = set()
    for fold in (0, 1):
        aware = when.replace(tzinfo=time_zone, fold=fold)
        round_trip = aware.astimezone(datetime.timezone.utc).astimezone(time_zone)
        if round_trip.replace(tzinfo=None) == when:
            valid_offsets.add(aware.utcoffset())
    if not valid_offsets:
        raise ServiceValidationError(
            "Alarm time does not exist in the Echo's timezone (DST transition)"
        )
    if len(valid_offsets) > 1:
        raise ServiceValidationError(
            "Alarm time is ambiguous in the Echo's timezone (DST transition)"
        )


def resolve_alarm_schedule(
    alarm_time: datetime.time,
    requested_days: list[str],
    time_zone: datetime.tzinfo | None,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve days/presets to an Alexa-local alarm time and repeat rule."""
    presets = set(ALARM_DAY_PRESETS) | set(ALARM_DATE_PRESETS)
    selected = set(requested_days)
    if selected & presets:
        if len(requested_days) != 1:
            raise ServiceValidationError(
                "Use today, tomorrow, weekdays, weekends or everyday alone; "
                "do not combine a preset with other days"
            )
        preset = requested_days[0]
        if preset in ALARM_DAY_PRESETS:
            days = list(ALARM_DAY_PRESETS[preset])
            return next_alarm_time(
                alarm_time, days, time_zone=time_zone
            ), alarm_recurrence(days)

        # One-off dates require the Echo's own timezone, not HA's fallback.
        if time_zone is None:
            raise ServiceValidationError(
                "The Echo's timezone is unavailable; cannot schedule today or tomorrow. "
                "Check the Echo's timezone settings or use a recurring schedule."
            )
        now = dt_util.now(time_zone).replace(tzinfo=None)
        date = now.date() + datetime.timedelta(days=1 if preset == "tomorrow" else 0)
        when = datetime.datetime.combine(date, alarm_time)
        _validate_local_alarm_time(when, time_zone)
        if when <= now:
            raise ServiceValidationError(
                f"The requested time for {preset} has already passed in the Echo's local timezone"
            )
        return when.isoformat(timespec="seconds"), None

    # Preserve v1.3.1 behaviour for empty days and individual weekdays.
    return (
        next_alarm_time(alarm_time, requested_days, time_zone=time_zone),
        alarm_recurrence(requested_days),
    )


def alarm_recurrence(days: list[str]) -> dict[str, Any] | None:
    """Return the alarms API repeat rule for days, None for a one-off."""
    if set(days) == set(ALARM_DAYS):
        return {"freq": "DAILY", "byDay": [], "interval": 1}
    if days:
        by_day = [day[:2].upper() for day in ALARM_DAYS if day in days]
        return {"freq": "WEEKLY", "byDay": by_day, "interval": 1}
    return None


def alarm_sound(alarm: dict[str, Any]) -> str | None:
    """Return the tone id to send back when changing an alarm."""
    if alarm.get("musicAlarmId"):
        return f"MUSIC-{alarm['musicAlarmId']}"
    return safe_get(alarm, ["sound", "id"])


def next_alarm_time(
    alarm_time: datetime.time,
    days: list[str],
    start: datetime.date | None = None,
    time_zone: datetime.tzinfo | None = None,
) -> str:
    """Return the next ring on one of days (any day if empty), not before start.

    Amazon reads the time in the Echo's own time zone, so pass that if known.
    """
    now = dt_util.now(time_zone).replace(tzinfo=None)
    when = datetime.datetime.combine(max(start or now.date(), now.date()), alarm_time)
    while True:
        if when <= now or (days and ALARM_DAYS[when.weekday()] not in days):
            when += datetime.timedelta(days=1)
            continue
        try:
            _validate_local_alarm_time(when, time_zone)
        except ServiceValidationError:
            if not days:
                # One-off alarms cannot represent a DST gap or fold.
                raise
            # For a recurring alarm, keep its repeat rule and choose the next
            # valid matching occurrence as the initial scheduledTime.
            when += datetime.timedelta(days=1)
            continue
        return when.isoformat(timespec="seconds")


def smart_home_group(group: dict[str, Any]) -> dict[str, Any]:
    """Return the fields of an Alexa smart-home group that services expose.

    Echo devices assigned to a group are not in ``applianceIds`` but in
    ``dmsEndpoints``. A member change writes ``applianceIds`` only, so the Echo
    assignments stay; they are listed as ``echo_devices`` for reference.
    """
    return {
        "id": group["groupId"],
        "name": group.get("name"),
        "appliance_ids": [
            appliance_id
            for appliance_id in group.get("applianceIds") or []
            if isinstance(appliance_id, str)
        ],
        "echo_devices": [
            {
                "serial_number": echo["deviceSerialNumber"],
                "device_type": echo.get("deviceType"),
            }
            for echo in group.get("dmsEndpoints") or []
            if isinstance(echo, dict) and echo.get("deviceSerialNumber")
        ],
    }


def smart_home_device(endpoint: dict[str, Any]) -> dict[str, Any]:
    """Return the IDs and name of an Alexa smart-home endpoint."""
    appliance = endpoint.get("legacyAppliance")
    if not isinstance(appliance, dict):
        appliance = {}
    return {
        "endpoint_id": endpoint.get("id"),
        "appliance_id": appliance.get("applianceId"),
        # The legacy name stays behind when a device is renamed in the app.
        "name": endpoint.get("friendlyName") or appliance.get("friendlyName"),
    }


@dataclass(frozen=True)
class AlexaServiceDef:
    """Definition for an Alexa Media custom service."""

    name: str  # service name as exposed in HA: alexa_media.<name>
    schema: vol.Schema  # voluptuous schema
    handler: str  # method name on AlexaMediaServices
    supports_response: SupportsResponse = SupportsResponse.NONE


SERVICE_DEFS: tuple[AlexaServiceDef, ...] = (
    AlexaServiceDef(
        name=SERVICE_FORCE_LOGOUT,
        schema=FORCE_LOGOUT_SCHEMA,
        handler="force_logout",
    ),
    AlexaServiceDef(
        name=SERVICE_UPDATE_LAST_CALLED,
        schema=LAST_CALL_UPDATE_SCHEMA,
        handler="last_call_handler",
    ),
    AlexaServiceDef(
        name=SERVICE_RESTORE_VOLUME,
        schema=RESTORE_VOLUME_SCHEMA,
        handler="restore_volume",
    ),
    AlexaServiceDef(
        name=SERVICE_GET_HISTORY_RECORDS,
        schema=GET_HISTORY_RECORDS_SCHEMA,
        handler="get_history_records",
    ),
    AlexaServiceDef(
        name=SERVICE_ENABLE_NETWORK_DISCOVERY,
        schema=ENABLE_NETWORK_DISCOVERY_SCHEMA,
        handler="enable_network_discovery",
    ),
    AlexaServiceDef(
        name=SERVICE_AMAZON_KIDS_ENABLE,
        schema=AMAZON_KIDS_ENABLE_SCHEMA,
        handler="amazon_kids_enable",
    ),
    AlexaServiceDef(
        name=SERVICE_AMAZON_KIDS_DISABLE,
        schema=AMAZON_KIDS_DISABLE_SCHEMA,
        handler="amazon_kids_disable",
    ),
    AlexaServiceDef(
        name=SERVICE_REPEAT_LAST_MESSAGE,
        schema=REPEAT_LAST_MESSAGE_SCHEMA,
        handler="repeat_last_message",
    ),
    AlexaServiceDef(
        name=SERVICE_CREATE_ALARM,
        schema=CREATE_ALARM_SCHEMA,
        handler="create_alarm",
    ),
    AlexaServiceDef(
        name="update_alarm",
        schema=UPDATE_ALARM_SCHEMA,
        handler="update_alarm",
    ),
    AlexaServiceDef(
        name="list_alarms",
        schema=LIST_ALARMS_SCHEMA,
        handler="list_alarms",
        supports_response=SupportsResponse.ONLY,
    ),
    AlexaServiceDef(
        name=SERVICE_ENABLE_ALARM,
        schema=ALARM_SCHEMA,
        handler="enable_alarm",
    ),
    AlexaServiceDef(
        name=SERVICE_DISABLE_ALARM,
        schema=ALARM_SCHEMA,
        handler="disable_alarm",
    ),
    AlexaServiceDef(
        name=SERVICE_DELETE_ALARM,
        schema=ALARM_SCHEMA,
        handler="delete_alarm",
    ),
    AlexaServiceDef(
        name=SERVICE_DELETE_TIMER,
        schema=DELETE_TIMER_SCHEMA,
        handler="delete_timer",
    ),
    AlexaServiceDef(
        name=SERVICE_SKIP_NEXT_ALARM,
        schema=ALARM_SCHEMA,
        handler="skip_next_alarm",
    ),
    AlexaServiceDef(
        name=SERVICE_GET_SMART_HOME_GROUPS,
        schema=SMART_HOME_SCHEMA,
        handler="get_smart_home_groups",
        supports_response=SupportsResponse.ONLY,
    ),
    AlexaServiceDef(
        name=SERVICE_CREATE_SMART_HOME_GROUP,
        schema=CREATE_SMART_HOME_GROUP_SCHEMA,
        handler="create_smart_home_group",
        supports_response=SupportsResponse.OPTIONAL,
    ),
    AlexaServiceDef(
        name=SERVICE_RENAME_SMART_HOME_GROUP,
        schema=RENAME_SMART_HOME_GROUP_SCHEMA,
        handler="rename_smart_home_group",
    ),
    AlexaServiceDef(
        name=SERVICE_SET_SMART_HOME_GROUP_MEMBERS,
        schema=SET_SMART_HOME_GROUP_MEMBERS_SCHEMA,
        handler="set_smart_home_group_members",
    ),
    AlexaServiceDef(
        name=SERVICE_DELETE_SMART_HOME_GROUP,
        schema=SMART_HOME_GROUP_SCHEMA,
        handler="delete_smart_home_group",
    ),
    AlexaServiceDef(
        name=SERVICE_RENAME_SMART_HOME_DEVICE,
        schema=RENAME_SMART_HOME_DEVICE_SCHEMA,
        handler="rename_smart_home_device",
    ),
    AlexaServiceDef(
        name=SERVICE_SET_SMART_HOME_DEVICE_ENABLED,
        schema=SET_SMART_HOME_DEVICE_ENABLED_SCHEMA,
        handler="set_smart_home_device_enabled",
    ),
    AlexaServiceDef(
        name=SERVICE_FORGET_SMART_HOME_DEVICE,
        schema=SMART_HOME_DEVICE_SCHEMA,
        handler="forget_smart_home_device",
    ),
    AlexaServiceDef(
        name=SERVICE_DISCOVER_SMART_HOME_DEVICES,
        schema=SMART_HOME_SCHEMA,
        handler="discover_smart_home_devices",
    ),
    AlexaServiceDef(
        name=SERVICE_GET_LISTS,
        schema=SMART_HOME_SCHEMA,
        handler="get_lists",
        supports_response=SupportsResponse.ONLY,
    ),
    AlexaServiceDef(
        name=SERVICE_CREATE_LIST,
        schema=CREATE_LIST_SCHEMA,
        handler="create_list",
        supports_response=SupportsResponse.OPTIONAL,
    ),
    AlexaServiceDef(
        name=SERVICE_RENAME_LIST,
        schema=RENAME_LIST_SCHEMA,
        handler="rename_list",
    ),
    AlexaServiceDef(
        name=SERVICE_ARCHIVE_LIST,
        schema=ARCHIVE_LIST_SCHEMA,
        handler="archive_list",
    ),
    AlexaServiceDef(
        name=SERVICE_DELETE_LIST,
        schema=LIST_SCHEMA,
        handler="delete_list",
    ),
)


class AlexaMediaServices:
    def __init__(
        self,
        hass: HomeAssistant,
        functions: dict[str, Callable[..., Any]] | None = None,
    ):
        self.hass = hass
        self._functions = functions if functions is not None else {}
        self._notification_writes: set[tuple[str, str, str]] = set()
        # AlexaPy reads a group and writes the whole document back, so two
        # changes to one group must not overlap or the later one undoes the other.
        self._smart_home_group_locks: dict[str, asyncio.Lock] = {}
        # AlexaPy finds a new group by its name among the groups that were not
        # there before the request, so two creations on one account must not
        # overlap or one of them can return the other's group.
        self._smart_home_create_locks: dict[str, asyncio.Lock] = {}

    async def register(self) -> None:
        """Register Alexa Media custom services."""
        for service_def in SERVICE_DEFS:
            handler = getattr(self, service_def.handler)
            self.hass.services.async_register(
                DOMAIN,
                service_def.name,
                handler,
                schema=service_def.schema,
                supports_response=service_def.supports_response,
            )

    async def unregister(self) -> None:
        """Unregister Alexa Media custom services."""
        for service_def in SERVICE_DEFS:
            self.hass.services.async_remove(DOMAIN, service_def.name)

    def _get_accounts(self, *, require_loaded: bool = True) -> dict[str, Any]:
        """Return usable accounts, allowing recovery during setup when requested."""
        accounts: dict[str, Any] = {}
        for email, runtime_data in iter_accounts(self.hass):
            entry = runtime_data.get("config_entry")
            key = getattr(entry, "entry_id", None) or f"{email}|{runtime_data.url}"
            accounts[key] = runtime_data
        # Recovery needs a live relogin handler and an entry that can still
        # recover: a login object alone can be a setup or unload window where
        # the event would be lost.
        recovery_states = {
            ConfigEntryState.LOADED,
            ConfigEntryState.SETUP_RETRY,
            ConfigEntryState.SETUP_ERROR,
            ConfigEntryState.SETUP_IN_PROGRESS,
        }

        def _eligible(account: dict[str, Any]) -> bool:
            if account.get("login_obj") is None:
                return False
            state = getattr(account.get("config_entry"), "state", None)
            if require_loaded:
                return state is ConfigEntryState.LOADED
            return bool(account.get("relogin_unsubs")) and state in recovery_states

        loaded = {
            key: account for key, account in accounts.items() if _eligible(account)
        }
        if not loaded:
            raise ServiceValidationError(
                "No eligible Alexa Media accounts found. Add or reload an account first."
            )
        return loaded

    @staticmethod
    def _validate_requested_emails(
        requested_emails: list[str] | None, accounts: dict[str, Any]
    ) -> None:
        """Reject requests that name accounts unavailable to this service."""
        if not requested_emails:
            return
        missing = []
        for email in requested_emails:
            matches = [
                account
                for account in accounts.values()
                if getattr(account, "email", None) == email
            ]
            if not matches:
                missing.append(email)
        if missing:
            raise ServiceValidationError(
                "No eligible Alexa Media account found for: " + ", ".join(missing)
            )

    async def force_logout(self, call: ServiceCall) -> bool:
        """Handle force logout service request.

        Arguments
            call.ATTR_EMAIL {List[str] | None}: List of case-sensitive Alexa emails.
                                                If None, all accounts are logged out.

        Returns
            bool -- True if at least one account was marked for relogin.
        """
        requested_emails = call.data.get(ATTR_EMAIL)
        _LOGGER.debug("Service force_logout called for: %s", requested_emails)

        accounts = self._get_accounts(require_loaded=False)
        self._validate_requested_emails(requested_emails, accounts)
        success = False

        for account_key, account_dict in accounts.items():
            email = getattr(account_dict, "email", "")
            if requested_emails and email not in requested_emails:
                continue

            login_obj = account_dict["login_obj"]

            # This is the effective “force logout” for this account: mark it as
            # requiring reauthentication and notify the user/UI.
            if report_relogin_required(
                self.hass, login_obj, email, require_status=False
            ):
                success = True
                _LOGGER.debug(
                    "Marked Alexa Media account %s for relogin via force_logout service",
                    hide_email(email),
                )

        if requested_emails and not success:
            _LOGGER.warning(
                "force_logout called for %s but no matching Alexa Media accounts were found",
                requested_emails,
            )

        return success

    @_catch_login_errors
    async def last_call_handler(self, call: ServiceCall) -> None:
        """Handle last call service request.

        Arguments
            call.ATTR_EMAIL: {List[str: None]}: List of case-sensitive Alexa emails.
                                                If None, all accounts are updated.
        """
        requested_emails = call.data.get(ATTR_EMAIL)
        update_last_called = self._functions.get("update_last_called")

        if not callable(update_last_called):
            _LOGGER.error(
                "update_last_called function not registered; cannot update last_called"
            )
            return

        _LOGGER.debug("Service update_last_called called for: %s", requested_emails)
        accounts = self._get_accounts()
        self._validate_requested_emails(requested_emails, accounts)

        tasks = []
        for account_dict in accounts.values():
            email = getattr(account_dict, "email", "")
            if requested_emails and email not in requested_emails:
                continue
            if account_dict.get("last_called_service_unloading"):
                continue

            login_obj = account_dict["login_obj"]
            existing_task = account_dict.get("service_update_last_called_task")
            if existing_task and not existing_task.done():
                if account_dict.get("service_update_last_called_login") is login_obj:
                    tasks.append(existing_task)
                    continue
                existing_task.cancel()

            async def _run_update_last_called(email: str, login_obj) -> None:
                try:
                    await update_last_called(login_obj)
                except asyncio.CancelledError:
                    raise
                except AlexapyLoginError:
                    report_relogin_required(self.hass, login_obj, email)
                except AlexapyConnectionError:
                    _LOGGER.error(
                        "Unable to connect to Alexa for %s;"
                        " check your network connection and try again",
                        hide_email(email),
                    )
                except Exception:  # pragma: no cover
                    _LOGGER.exception(
                        "Unexpected error updating last_called for %s",
                        hide_email(email),
                    )
                finally:
                    # Clean up task reference when done
                    account = get_account_or_none(
                        self.hass, email, getattr(login_obj, "url", None)
                    )
                    if (
                        account is not None
                        and account.get("service_update_last_called_task")
                        is asyncio.current_task()
                    ):
                        account.pop("service_update_last_called_task", None)
                        account.pop("service_update_last_called_login", None)

            # Store task handle for proper cleanup on unload
            task = self.hass.async_create_task(
                _run_update_last_called(email, login_obj),
                name=f"alexa_media.update_last_called.{hide_email(email)}",
            )
            account_dict["service_update_last_called_task"] = task
            account_dict["service_update_last_called_login"] = login_obj
            tasks.append(task)

        # Unload can cancel one account without ending the wait for the others.
        # Cancelling this caller must leave work shared with other callers running.
        await asyncio.gather(
            *(asyncio.shield(task) for task in tasks), return_exceptions=True
        )

    async def _check_entity_permissions(
        self, call: ServiceCall, entity_ids: Sequence[str], permission: str
    ) -> None:
        """Authorize all targets before resolving or acting on any of them."""
        if not (user_id := call.context.user_id):
            return
        user = await self.hass.auth.async_get_user(user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        for entity_id in entity_ids:
            if not user.permissions.check_entity(entity_id, permission):
                raise Unauthorized(
                    context=call.context,
                    entity_id=entity_id,
                    permission=permission,
                )

    async def restore_volume(self, call: ServiceCall) -> bool:
        """Handle restore volume service request.

        Arguments:
            call.ATTR_ENTITY_ID {str: None} -- Alexa Media Player entity.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        _LOGGER.debug("Service restore_volume called for: %s", entity_id)

        # Retrieve the entity registry and entity entry
        entity_registry = er.async_get(self.hass)
        entity_entry = entity_registry.async_get(entity_id)

        if not entity_entry:
            _LOGGER.error("Entity %s not found in registry", entity_id)
            return False

        # Retrieve the state and attributes
        state = self.hass.states.get(entity_id)
        if not state:
            _LOGGER.warning("Entity %s has no state; cannot restore volume", entity_id)
            return False

        previous_volume = state.attributes.get("previous_volume")
        current_volume = state.attributes.get("volume_level")

        if previous_volume is None:
            _LOGGER.warning(
                "Previous volume not found for %s; attempting to use current volume level: %s",
                entity_id,
                current_volume,
            )
            previous_volume = current_volume

        if previous_volume is None:
            _LOGGER.warning(
                "No valid volume levels found for entity %s; cannot restore volume",
                entity_id,
            )
            return False

        # Call the volume_set service with the retrieved volume
        await self.hass.services.async_call(
            domain="media_player",
            service="volume_set",
            service_data={
                "volume_level": previous_volume,
            },
            target={"entity_id": entity_id},
            context=call.context,
            blocking=True,
        )

        _LOGGER.debug("Volume restored to %s for entity %s", previous_volume, entity_id)
        return True

    def _resolve_device(self, entity_id):
        """Resolve a media_player entity_id to (login_obj, serial, device_type)."""
        entity_registry = er.async_get(self.hass)
        entity_entry = entity_registry.async_get(entity_id)
        if not entity_entry or entity_entry.platform != DOMAIN:
            _LOGGER.error("Entity %s not found or not part of %s", entity_id, DOMAIN)
            return None, None, None
        unique_id = entity_entry.unique_id
        for account_dict in self._get_accounts().values():
            # The entity map is per account, so the owning marketplace wins even
            # when another entry uses the same email.
            entities = account_dict.get("entities", {}).get("media_player", {})
            if not isinstance(entities, dict):
                continue
            for serial, entity in entities.items():
                if getattr(entity, "unique_id", None) != unique_id:
                    continue
                devices = account_dict.get("devices", {}).get("media_player", {})
                device = devices.get(serial) if isinstance(devices, dict) else None
                device_type = (
                    device.get("deviceType") if isinstance(device, dict) else None
                )
                return account_dict.get("login_obj"), serial, device_type
        _LOGGER.error("No Alexa Media account/device found for entity %s", entity_id)
        return None, None, None

    async def _resolve_child_id(self, login_obj, child):
        """Resolve a child (directedId or first name) to its directedId."""
        if child and child.startswith("amzn1.account"):
            return child
        profiles = await AlexaAPI.get_child_profiles(login_obj) or []
        for profile in profiles:
            if (profile.get("firstName") or "").lower() == (child or "").lower():
                return profile.get("directedId")
        _LOGGER.error("Child profile '%s' not found in household", child)
        return None

    async def _async_refresh_kids(self, login_obj) -> None:
        """Refresh the shared Amazon Kids state of the account."""
        for account_dict in iter_account_runtime_data(self.hass):
            if account_dict.get("login_obj") is not login_obj:
                continue
            kids_state = account_dict.get("amazon_kids")
            if kids_state is not None:
                await kids_state.async_refresh()
            return

    @_catch_login_errors
    async def amazon_kids_enable(self, call: ServiceCall) -> bool:
        """Enable Amazon Kids on a device by assigning it to a child profile.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_CHILD {str} -- Child first name or directedId.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        child = call.data.get(ATTR_CHILD)
        login_obj, serial, device_type = self._resolve_device(entity_id)
        if not login_obj:
            return False
        child_id = await self._resolve_child_id(login_obj, child)
        if not child_id:
            return False
        await AlexaAPI.enable_child_mode(login_obj, serial, device_type, child_id)
        _LOGGER.debug("Enabled Amazon Kids on %s for child %s", entity_id, child)
        await self._async_refresh_kids(login_obj)
        return True

    @_catch_login_errors
    async def amazon_kids_disable(self, call: ServiceCall) -> bool:
        """Disable Amazon Kids on a device (unassign it from any child).

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, device_type = self._resolve_device(entity_id)
        if not login_obj:
            return False
        await AlexaAPI.disable_child_mode(login_obj, serial, device_type)
        _LOGGER.debug("Disabled Amazon Kids on %s", entity_id)
        await self._async_refresh_kids(login_obj)
        return True

    async def repeat_last_message(self, call: ServiceCall) -> None:
        """Handle repeat last message service request.

        Arguments:
            call.ATTR_ENTITY_ID {List[str]} -- Alexa Media Player entities.

        """
        entity_ids = call.data[ATTR_ENTITY_ID]
        await self._check_entity_permissions(call, entity_ids, POLICY_CONTROL)
        _LOGGER.debug("Service repeat_last_message called for: %s", entity_ids)
        media_players = {
            entity.entity_id: entity
            for account_dict in self._get_accounts().values()
            for entity in account_dict["entities"]["media_player"].values()
            # Disabled entities get an entity_id but are never added to hass
            if entity.hass
        }

        async def _repeat(entity_id: str) -> None:
            if entity_id not in media_players:
                raise ServiceValidationError(
                    f"Entity {entity_id} not found or not part of {DOMAIN}"
                )
            await media_players[entity_id].async_repeat_last_message()

        # Send together so alexapy can queue them into one sequence
        results = await asyncio.gather(
            *(_repeat(entity_id) for entity_id in entity_ids), return_exceptions=True
        )
        errors = []
        validation_only = True
        for entity_id, result in zip(entity_ids, results):
            if isinstance(result, ServiceValidationError):
                errors.append(str(result))
            elif isinstance(result, (HomeAssistantError, AlexapyError, TimeoutError)):
                validation_only = False
                # alexapy often raises without a message
                errors.append(f"{entity_id}: {str(result) or type(result).__name__}")
            elif isinstance(result, BaseException):
                raise result
        if errors:
            message = "; ".join(errors)
            if validation_only:
                raise ServiceValidationError(message)
            raise HomeAssistantError(message)

    def _resolve_alarm_device(self, entity_id, *, require_valid_zone=False):
        """Resolve a media_player entity_id to (login_obj, serial, device_type, time_zone)."""
        login_obj, serial, device_type = self._resolve_device(entity_id)
        if not login_obj:
            raise ServiceValidationError(f"{entity_id} is not an Alexa Media device")
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        time_zone_id = safe_get(
            account,
            ["devices", "media_player", serial, "timeZoneId"],
        )
        time_zone = None
        if isinstance(time_zone_id, str) and time_zone_id:
            try:
                time_zone = dt_util.get_time_zone(time_zone_id)
            except ValueError:
                _LOGGER.debug("Invalid alarm timezone for %s", entity_id)
        if require_valid_zone and time_zone_id not in (None, "") and time_zone is None:
            raise ServiceValidationError("The Echo's timezone is invalid")
        return login_obj, serial, device_type, time_zone

    def _resolve_alarm(self, entity_id, alarm_id, *, require_valid_zone=False):
        """Resolve an alarm without searching other notification kinds."""
        return self._resolve_notification(
            entity_id, alarm_id, "Alarm", require_valid_zone=require_valid_zone
        )

    def _resolve_notification(
        self, entity_id, notification_id, kind, *, require_valid_zone=False
    ):
        """Resolve an ID or index within one notification kind on an Echo."""
        login_obj, serial, _, time_zone = self._resolve_alarm_device(
            entity_id, require_valid_zone=require_valid_zone
        )
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        notifications = safe_get(account, ["notifications", serial, kind], {})
        for index, notification in notifications.items():
            if notification_id in (index, notification.get("id")):
                return login_obj, serial, notification, time_zone
        raise ServiceValidationError(
            f"{kind} {notification_id} not found on {entity_id}"
        )

    def _alarm_write(self, serial: str, index: str):
        """Keep edits and other writes to one alarm from overtaking each other."""
        return self._notification_write(serial, index, "alarm")

    @contextmanager
    def _notification_write(self, serial: str, index: str, kind: str):
        """Serialize writes to the same notification within its kind."""
        if not isinstance(index, str) or not index.strip():
            raise ServiceValidationError(f"Missing or invalid {kind} index")
        key = (kind, serial, index)
        if key in self._notification_writes:
            raise HomeAssistantError(f"A change is already in progress for this {kind}")
        self._notification_writes.add(key)
        try:
            yield
        finally:
            self._notification_writes.remove(key)

    def _alarm_login_current(self, login) -> bool:
        """Reauthentication can replace the login on the same account."""
        account = get_account_or_none(self.hass, login.email, login.url)
        return account is not None and account.get("login_obj") is login

    async def _report_alarm_login_error(self, login) -> None:
        """Request one relogin for failures that overlap, none for an old session."""
        # Other reads wait for this test, so a timeout here must not end it.
        await asyncio.shield(async_recover_login(self.hass, login))

    async def _change_alarm(
        self,
        request,
        login_obj,
        serial,
        entity_id,
        service,
        *,
        reconcile_on_error=False,
    ) -> bool:
        """Send an alarm change and refresh the alarm list, or raise if it failed."""
        success = False
        refresh_on_failure = service == "update_alarm"
        try:
            success = await request
            if reconcile_on_error and success is False:
                # AlexaPy can return False after retrying a DELETE whose
                # response was lost. Only a fresh read can reconcile the outcome.
                refresh_on_failure = True
                raise _AmbiguousNotificationWrite(
                    f"Amazon did not confirm {service} for {entity_id}"
                )
        except asyncio.CancelledError:
            if reconcile_on_error:
                refresh_on_failure = True
            raise
        except AlexapyLoginError as err:
            refresh_on_failure = False
            await self._report_alarm_login_error(login_obj)
            raise HomeAssistantError(
                f"Alexa login failed during {service} for {entity_id}"
            ) from err
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            TimeoutError,
            ClientError,
        ) as err:
            error_type = HomeAssistantError
            if reconcile_on_error and not isinstance(err, AlexapyTooManyRequestsError):
                refresh_on_failure = True
                error_type = _AmbiguousNotificationWrite
            raise error_type(
                f"Couldn't reach Amazon for {service} on {entity_id}"
            ) from err
        finally:
            # Amazon can apply an edit even when the response is lost.
            schedule_refresh = self._functions.get("schedule_notifications_refresh")
            if (success or refresh_on_failure) and callable(schedule_refresh):
                schedule_refresh(
                    self.hass,
                    login_obj.email,
                    device_serial=serial,
                    reason=service,
                    url=getattr(login_obj, "url", None),
                )
        if not success:
            raise HomeAssistantError(f"Amazon refused {service} for {entity_id}")
        return True

    @staticmethod
    def _music_key(provider: str, entity: str) -> str:
        """Use an exact, case-insensitive provider and content match."""
        return f"{provider.strip().casefold()}\n{entity.strip().casefold()}"

    def _cached_music_assets(self, login_obj) -> dict[str, str]:
        """Read valid music assets from currently known account notifications."""
        import uuid

        result = {}
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        notifications = account.get("notifications", {}) if account else {}
        for device_notifications in notifications.values():
            if not isinstance(device_notifications, dict):
                continue
            alarms = device_notifications.get("Alarm", {})
            if not isinstance(alarms, dict):
                continue
            for alarm in alarms.values():
                if not isinstance(alarm, dict):
                    continue
                provider = alarm.get("provider")
                entity = alarm.get("musicEntity")
                asset_id = alarm.get("musicAlarmId")
                if not all(
                    isinstance(v, str) and v.strip()
                    for v in (provider, entity, asset_id)
                ):
                    continue
                try:
                    uuid.UUID(asset_id)
                except ValueError:
                    continue
                result[self._music_key(provider, entity)] = asset_id
        return result

    async def _validate_alarm_sound(self, login, serial, sound_id) -> None:
        """Refuse a sound the target Echo doesn't offer; Alexa would replace it."""
        account = get_account_or_none(self.hass, login.email, login.url)
        if sound_id.startswith("MUSIC-"):
            alarms = safe_get(account, ["notifications", serial, "Alarm"], {})
            if all(alarm_sound(alarm) != sound_id for alarm in alarms.values()):
                raise ServiceValidationError("No alarm on this Echo uses this music")
            return
        device = safe_get(account, ["devices", "media_player", serial], {})
        try:
            sounds = await AlexaAPI.get_notification_sounds(
                login,
                serial,
                device.get("deviceType"),
                device.get("softwareVersion", ""),
            )
        except AlexapyLoginError as err:
            await self._report_alarm_login_error(login)
            raise HomeAssistantError(
                "Alexa login failed while reading the alarm sounds"
            ) from err
        except (AlexapyError, TimeoutError, ClientError) as err:
            raise HomeAssistantError("Could not read the alarm sounds") from err
        if not sounds:
            raise HomeAssistantError("Could not read the alarm sounds. Retry shortly.")
        if sound_id not in [s.get("id") for s in sounds if isinstance(s, dict)]:
            raise ServiceValidationError("Unknown alarm sound for this Echo")
        if not self._alarm_login_current(login):
            raise HomeAssistantError("Alexa login changed. Retry the alarm action.")

    async def create_alarm(self, call: ServiceCall) -> bool:
        """Create an alarm on a device.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_TIME {time} -- Time the alarm rings.
            call.ATTR_DAYS {list[str]} -- Days to repeat on, empty for a one-off.
            call.smart_alarm_window {int} -- Smart alarm wake-up window in minutes.
            call.wake_up_lights {bool} -- Turn wake-up lights on or off.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        days = call.data.get(ATTR_DAYS)
        alarm_type = call.data.get("alarm_type", "default")
        music_provider = call.data.get("music_provider")
        music_entity = call.data.get("music_entity")
        sound_id = call.data.get("sound_id")
        if sound_id and (alarm_type == "music" or music_provider or music_entity):
            raise ServiceValidationError("Choose either sound_id or music parameters")
        if alarm_type == "music":
            if not music_provider or not music_entity:
                raise ServiceValidationError(
                    "Music alarms require both music_provider and music_entity"
                )
        elif music_provider or music_entity:
            raise ServiceValidationError("Music parameters require alarm_type: music")
        extensions = alarm_extensions(
            call.data.get(ATTR_SMART_ALARM_WINDOW), call.data.get(ATTR_WAKE_UP_LIGHTS)
        )
        if extensions and not _alexapy_sends_alarm_extensions():
            raise ServiceValidationError(
                "Smart alarm and wake-up lights need a newer AlexaPy that can "
                "send alarm extensions. No alarm created."
            )
        login_obj, serial, device_type, time_zone = self._resolve_alarm_device(
            entity_id, require_valid_zone=True
        )
        schedule = resolve_alarm_schedule(call.data.get(ATTR_TIME), days, time_zone)
        if sound_id:
            await self._validate_alarm_sound(login_obj, serial, sound_id)
            # The lookup can cross midnight or the alarm time itself.
            if schedule != resolve_alarm_schedule(
                call.data.get(ATTR_TIME), days, time_zone
            ):
                raise HomeAssistantError(
                    "The alarm date changed while reading the sounds. Retry."
                )
        alarm_when, alarm_repeat = schedule
        if alarm_type == "music":
            import uuid

            # Read only current Alexa notification metadata; never persist IDs.
            cached = self._cached_music_assets(login_obj)
            music_alarm_id = cached.get(self._music_key(music_provider, music_entity))
            if not music_alarm_id:
                raise ServiceValidationError(
                    f"No cached Alexa music alarm for '{music_entity}' on "
                    f"'{music_provider}'. Create the selection in Alexa first "
                    "and refresh Alexa Media Player notifications. No alarm created."
                )
            try:
                uuid.UUID(music_alarm_id)
            except (ValueError, TypeError, AttributeError) as err:
                raise ServiceValidationError(
                    "Cached music alarm ID is invalid"
                ) from err
        create_args = (
            login_obj,
            serial,
            device_type,
            alarm_when,
            alarm_repeat,
            f"MUSIC-{music_alarm_id}" if alarm_type == "music" else sound_id,
        )
        return await self._change_alarm(
            (
                AlexaAPI.create_alarm(*create_args, extensions=extensions)
                if extensions
                else AlexaAPI.create_alarm(*create_args)
            ),
            login_obj,
            serial,
            entity_id,
            SERVICE_CREATE_ALARM,
        )

    async def update_alarm(self, call: ServiceCall) -> bool:
        """Edit an alarm, keeping its on/off state, and its sound unless one is chosen."""
        entity_id = call.data[ATTR_ENTITY_ID]
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login, serial, alarm, zone = self._resolve_alarm(
            entity_id, call.data[ATTR_ALARM_ID]
        )
        if alarm.get("status") not in ("ON", "OFF"):
            raise ServiceValidationError("Only active or disabled alarms can be edited")
        if zone is None:
            raise ServiceValidationError("The Echo's timezone is unavailable")
        index = alarm.get("notificationIndex")
        if (
            not isinstance(index, str)
            or not index.strip()
            or not isinstance(alarm.get("id"), str)
            or not alarm["id"].strip()
            or alarm.get("deviceSerialNumber") != serial
            or alarm.get("type") not in ("Alarm", "MusicAlarm")
        ):
            raise ServiceValidationError("Missing or invalid alarm identity")
        music = alarm.get("musicAlarmId")
        if (
            music is not None
            or alarm["type"] == "MusicAlarm"
            or alarm.get("musicEntity")
        ) and (not isinstance(music, str) or not music.strip()):
            raise ServiceValidationError("Missing music asset ID")
        sound = alarm_sound(alarm)
        if not isinstance(sound, str) or not sound.strip():
            raise ServiceValidationError("Cannot preserve the alarm's sound")
        if alarm.get("recurringPattern") == "P1M":
            raise ServiceValidationError("Monthly alarms cannot be edited")

        with self._alarm_write(serial, index):
            if new_sound := call.data.get("sound_id"):
                await self._validate_alarm_sound(login, serial, new_sound)
                sound = new_sound
            await self._verify_active_alarm(login, serial, alarm, zone)
            clock = call.data[ATTR_TIME]
            if call.data.get(ATTR_DAYS) is not None:
                when, recurrence = resolve_alarm_schedule(
                    clock, call.data[ATTR_DAYS], zone
                )
            else:
                when, recurrence = self._preserve_schedule(alarm, clock, zone)
            if alarm["status"] == "OFF":
                ring = datetime.datetime.fromisoformat(when).replace(tzinfo=zone)
                if ring - dt_util.now(datetime.UTC) <= DISABLED_ALARM_LEAD:
                    raise ServiceValidationError(
                        "Choose a time more than five minutes ahead for a disabled alarm"
                    )
            change = self._change_alarm(
                AlexaAPI.update_alarm(login, index, when, recurrence, sound),
                login,
                serial,
                entity_id,
                "update_alarm",
            )
            if alarm["status"] == "ON":
                return await change
            # Finish even if the caller stops waiting, or the alarm could stay on.
            task = asyncio.create_task(
                self._change_disabled_alarm(change, login, serial, index)
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                while not task.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait([task])
                raise

    async def _change_disabled_alarm(self, change, login, serial, index) -> bool:
        """Edit a disabled alarm, which Amazon turns on, and turn it off again."""
        account = get_account_or_none(self.hass, login.email, login.url)
        # Notification reads show the alarm as off until this is done.
        restored = account["alarms_restored"]
        restored[serial, index] = math.inf
        try:
            async with asyncio.timeout(ALARM_REQUEST_TIMEOUT):
                return await change
        except TimeoutError as err:
            raise HomeAssistantError("Couldn't reach Amazon to edit the alarm") from err
        finally:
            # Amazon can have applied an edit that failed here.
            disabled = await self._disable_edited_alarm(account, serial, index)
            restored[serial, index] = time.monotonic() if disabled else 0
            schedule_refresh = self._functions.get("schedule_notifications_refresh")
            if callable(schedule_refresh):
                schedule_refresh(
                    self.hass,
                    login.email,
                    device_serial=serial,
                    reason="update_alarm",
                    url=login.url,
                )
            if not disabled:
                raise HomeAssistantError(
                    "The alarm may be on. Turn it off in the Alexa app."
                )

    async def _disable_edited_alarm(self, account, serial, index) -> bool:
        """Turn the alarm off; Amazon can refuse the first request after an edit."""
        for delay in (1, 0):
            # Reauthentication can replace the login meanwhile.
            login = account["login_obj"]
            try:
                async with asyncio.timeout(ALARM_REQUEST_TIMEOUT):
                    try:
                        if await AlexaAPI.disable_alarm(login, index):
                            return True
                    except AlexapyLoginError:
                        await self._report_alarm_login_error(login)
            except (AlexapyError, TimeoutError, ClientError) as err:
                _LOGGER.debug(
                    "%s: Unable to turn off an edited alarm on %s: %s",
                    hide_email(login.email),
                    hide_serial(serial),
                    err,
                )
            await asyncio.sleep(delay)
        return False

    @staticmethod
    def _preserve_schedule(alarm, clock, zone):
        """Keep the repeat rule or the date of a future one-off alarm."""
        rule = alarm.get("rRuleData")
        if rule is None:
            rule = {}
        # AlexaPy rebuilds a daily or weekly rule without an end bound.
        if (
            not isinstance(rule, dict)
            or rule.get("interval") not in (None, 1)
            or any(rule.get(k) is not None for k in ("until", "endDate", "count"))
            or rule.get("freq") not in (None, "DAILY", "WEEKLY")
        ):
            raise ServiceValidationError("Cannot preserve this alarm recurrence")
        weekdays = rule.get("byWeekDays")
        allowed = tuple(day[:2].upper() for day in ALARM_DAYS)
        if weekdays is not None and (
            not isinstance(weekdays, list)
            or any(day not in allowed for day in weekdays)
        ):
            raise ServiceValidationError("Invalid alarm recurrence")
        try:
            days = alarm_days(alarm)
            if days:
                return next_alarm_time(clock, days, time_zone=zone), alarm_recurrence(
                    days
                )
            if alarm.get("recurringPattern") or rule:
                raise ServiceValidationError("Cannot preserve unknown alarm recurrence")
            start = datetime.date.fromisoformat(alarm.get("originalDate"))
        except (TypeError, ValueError) as err:
            raise ServiceValidationError("Invalid alarm schedule") from err
        return next_alarm_time(clock, [], start, zone), None

    async def _read_notifications(self, login, **kwargs) -> list:
        """Read the notifications from Alexa, once more after a skipped read."""
        try:
            rows = await AlexaAPI.get_notifications(login, **kwargs)
            if rows is None:
                await asyncio.sleep(ALEXAPY_NOTIFICATION_COOLDOWN)
                if not self._alarm_login_current(login):
                    raise HomeAssistantError(
                        "Alexa login changed. Retry the alarm edit."
                    )
                rows = await AlexaAPI.get_notifications(login, **kwargs)
        except AlexapyLoginError as err:
            await self._report_alarm_login_error(login)
            raise HomeAssistantError(
                "Alexa login failed while checking the alarm"
            ) from err
        except (AlexapyError, TimeoutError, ClientError) as err:
            raise HomeAssistantError("Could not verify the alarm with Alexa") from err
        if not isinstance(rows, list):
            raise HomeAssistantError("Could not verify the alarm. Retry shortly.")
        return rows

    async def _verify_active_alarm(self, login, serial, alarm, zone):
        """Refuse a stale selection, especially an alarm turned off in the app."""
        url = getattr(login, "url", None)
        account = get_account_or_none(self.hass, login.email, url)
        index = alarm["notificationIndex"]
        fields = (
            "id",
            "deviceSerialNumber",
            "status",
            "version",
            "type",
            "originalDate",
            "originalTime",
            "recurringPattern",
            "rRuleData",
            "musicAlarmId",
            "musicEntity",
            "sound",
        )
        expected = deepcopy({field: alarm.get(field) for field in fields})
        rows = await self._read_notifications(login)
        matches = [
            row
            for row in rows
            if isinstance(row, dict)
            and row.get("deviceSerialNumber") == serial
            and row.get("notificationIndex") == index
        ]
        current = get_account_or_none(self.hass, login.email, url)
        # Any refresh replaces the cached alarm, so compare what it says.
        cached = safe_get(current, ["notifications", serial, "Alarm", index])
        device_zone = safe_get(
            current, ["devices", "media_player", serial, "timeZoneId"]
        )
        if (
            current is not account
            or current is None
            or current.get("login_obj") is not login
            or {serial, "*"}.intersection(current.get("notifications_pending", set()))
            or not isinstance(cached, dict)
            or device_zone != str(zone)
            or cached.get("notificationIndex") != index
            or len(matches) != 1
            or any(
                row.get(k) != v
                for row in (matches[0], cached)
                for k, v in expected.items()
            )
        ):
            raise HomeAssistantError(
                "The alarm or device changed. Refresh the list and retry."
            )

    async def list_alarms(self, call: ServiceCall) -> dict[str, Any]:
        """Return cached Alexa alarm metadata without exposing serials or IDs."""
        entity_id = call.data[ATTR_ENTITY_ID]
        await self._check_entity_permissions(call, (entity_id,), POLICY_READ)
        login_obj, serial, _, _ = self._resolve_alarm_device(entity_id)
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        alarms = safe_get(account, ["notifications", serial, "Alarm"], {}) or {}
        result = []
        for alarm in alarms.values():
            result.append(
                {
                    "date": alarm.get("originalDate"),
                    "time": alarm.get("originalTime"),
                    "status": alarm.get("status"),
                    "recurring_pattern": alarm.get("recurringPattern"),
                    "days": alarm_days(alarm),
                    "is_music": bool(alarm.get("musicAlarmId")),
                    "music_entity": alarm.get("musicEntity"),
                    "provider": alarm.get("provider"),
                    "sound": safe_get(alarm, ["sound", "displayName"]),
                }
            )
        result.sort(key=lambda a: (a["date"] or "", a["time"] or ""))
        return {"entity_id": entity_id, "alarms": result, "count": len(result)}

    async def enable_alarm(self, call: ServiceCall) -> bool:
        """Turn an alarm on.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, alarm, time_zone = self._resolve_alarm(
            entity_id, call.data.get(ATTR_ALARM_ID), require_valid_zone=True
        )
        index = alarm.get("notificationIndex")
        with self._alarm_write(serial, index):
            # Enabling sends the schedule and sound again, and the cached ones may
            # predate an edit.
            rows = await self._read_notifications(login_obj, skip_cooldown=True)
            alarm = next(
                (
                    row
                    for row in rows
                    if isinstance(row, dict)
                    and row.get("deviceSerialNumber") == serial
                    and row.get("notificationIndex") == index
                ),
                None,
            )
            if alarm is None or not self._alarm_login_current(login_obj):
                raise HomeAssistantError("The alarm changed. Refresh and retry.")
            try:
                alarm_time = datetime.time.fromisoformat(alarm["originalTime"][:8])
                start = datetime.date.fromisoformat(alarm["originalDate"])
            except (KeyError, TypeError, ValueError) as err:
                raise ServiceValidationError(
                    f"Alarm {alarm.get('id')} on {entity_id} has no time"
                ) from err
            days = alarm_days(alarm)
            if alarm.get("recurringPattern") and not days:
                raise ServiceValidationError(
                    f"Can't tell when alarm {alarm.get('id')} on {entity_id} repeats"
                )
            when = next_alarm_time(alarm_time, days, start, time_zone)
            return await self._change_alarm(
                AlexaAPI.enable_alarm(login_obj, index, when, alarm_sound(alarm)),
                login_obj,
                serial,
                entity_id,
                SERVICE_ENABLE_ALARM,
            )

    async def disable_alarm(self, call: ServiceCall) -> bool:
        """Turn an alarm off without deleting it.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, alarm, _ = self._resolve_alarm(
            entity_id, call.data.get(ATTR_ALARM_ID)
        )
        with self._alarm_write(serial, alarm.get("notificationIndex")):
            return await self._change_alarm(
                AlexaAPI.disable_alarm(login_obj, alarm["notificationIndex"]),
                login_obj,
                serial,
                entity_id,
                SERVICE_DISABLE_ALARM,
            )

    async def skip_next_alarm(self, call: ServiceCall) -> bool:
        """Request skipping the next occurrence of an active recurring alarm."""
        entity_id = call.data[ATTR_ENTITY_ID]
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, alarm, _ = self._resolve_alarm(
            entity_id, call.data[ATTR_ALARM_ID]
        )
        index = alarm.get("notificationIndex")
        if not isinstance(index, str) or not index:
            raise ServiceValidationError(
                f"Alarm on {entity_id} has no notification index"
            )
        if alarm.get("status") != "ON" or not alarm_days(alarm):
            raise ServiceValidationError(
                f"Only active recurring alarms can be skipped on {entity_id}"
            )
        with self._alarm_write(serial, alarm.get("notificationIndex")):
            return await self._change_alarm(
                AlexaAPI.skip_next_alarm(login_obj, index),
                login_obj,
                serial,
                entity_id,
                SERVICE_SKIP_NEXT_ALARM,
            )

    async def delete_alarm(self, call: ServiceCall) -> bool:
        """Delete an alarm.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, alarm, _ = self._resolve_alarm(
            entity_id, call.data.get(ATTR_ALARM_ID)
        )
        # Send Amazon's own fields back. date_time is ours, and the sensors turn
        # a snoozed alarm's snoozedToTime into a datetime, which isn't JSON.
        notification = {
            k: v
            for k, v in alarm.items()
            if k != "date_time" and not isinstance(v, datetime.datetime)
        }
        with self._alarm_write(serial, alarm.get("notificationIndex")):
            return await self._change_alarm(
                AlexaAPI.delete_notification(login_obj, notification),
                login_obj,
                serial,
                entity_id,
                SERVICE_DELETE_ALARM,
            )

    async def delete_timer(self, call: ServiceCall) -> bool:
        """Delete an Echo timer by its ID or notification index."""
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        login_obj, serial, timer, _ = self._resolve_notification(
            entity_id, call.data.get(ATTR_TIMER_ID), "Timer"
        )
        notification = {
            k: v
            for k, v in timer.items()
            if k != "date_time" and not isinstance(v, datetime.datetime)
        }
        with self._notification_write(serial, timer.get("notificationIndex"), "timer"):
            account = get_account_or_none(
                self.hass, login_obj.email, getattr(login_obj, "url", None)
            )
            sensor = safe_get(account, ["entities", "sensor", serial, "Timer"])
            pending = (
                sensor.begin_timer_cancellation(notification)
                if sensor is not None
                else None
            )
            success: bool | None = False
            try:
                success = await self._change_alarm(
                    AlexaAPI.delete_notification(login_obj, notification),
                    login_obj,
                    serial,
                    entity_id,
                    SERVICE_DELETE_TIMER,
                    reconcile_on_error=True,
                )
                return success
            except (asyncio.CancelledError, _AmbiguousNotificationWrite):
                success = None
                raise
            finally:
                if sensor is not None:
                    sensor.finish_timer_cancellation(pending, success=success)

    async def get_history_records(self, call: ServiceCall) -> bool:
        """Handle request to get history records and store them on the entity."""
        entity_id = call.data.get(ATTR_ENTITY_ID)
        # Fetching history publishes it to the entity's state attributes.
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        number_of_entries = call.data.get(ATTR_NUM_ENTRIES)

        # Validate number_of_entries
        try:
            number_of_entries_int = int(number_of_entries)
        except (TypeError, ValueError):
            _LOGGER.exception(
                "Service get_history_records for %s has invalid entries value: %s",
                entity_id,
                number_of_entries,
            )
            return False

        if number_of_entries_int <= 0:
            _LOGGER.error(
                "Service get_history_records for %s with %s entries is invalid; must be > 0",
                entity_id,
                number_of_entries_int,
            )
            return False

        _LOGGER.debug(
            "Service get_history_records for: %s with %s entries",
            entity_id,
            number_of_entries_int,
        )

        # Validate the target entity
        entity_registry = er.async_get(self.hass)
        entity_entry = entity_registry.async_get(entity_id)
        if not entity_entry or entity_entry.platform != DOMAIN:
            _LOGGER.error("Entity %s not found or not part of %s", entity_id, DOMAIN)
            return False
        target_serial_number = entity_entry.unique_id

        history_data_total: list[dict[str, Any]] = []

        async def _collect_history_for_account(login_obj) -> bool:
            """Collect matching history for one account; False if the read failed."""
            # Get the history records. Input: time_from, time_to (both None here).
            history_data = await AlexaAPI.get_customer_history_records(
                login_obj, None, None
            )
            # alexapy returns None for a failed read (such as an HTTP error or an
            # invalid payload). It returns [] for an empty history and also for a
            # null customerHistoryRecords, which this check cannot tell apart.
            if history_data is None:
                return False

            for item in history_data:
                summary = safe_get(item, ["description", "summary"], "")
                device_serial_number = item.get("deviceSerialNumber")
                timestamp = item.get("creationTimestamp")

                if (
                    not summary
                    or summary == ","
                    or device_serial_number != target_serial_number
                    or timestamp is None
                ):
                    continue

                entry = {
                    "timestamp": timestamp,
                    "summary": summary,
                    "response": item.get("alexaResponse", ""),
                }
                history_data_total.append(entry)
            return True

        # Publish only a complete read, never an empty or partial failed refresh.
        history_fetch_failed = False
        for account_key, account_dict in self._get_accounts().items():
            email = getattr(account_dict, "email", "")
            login_obj = account_dict["login_obj"]
            try:
                if not await _collect_history_for_account(login_obj):
                    history_fetch_failed = True
                    _LOGGER.error(
                        "No history returned for %s",
                        hide_email(email),
                    )
            except AlexapyConnectionError:
                history_fetch_failed = True
                _LOGGER.exception(
                    "Error retrieving history for %s",
                    hide_email(email),
                )
            except AlexapyLoginError:
                history_fetch_failed = True
                _LOGGER.exception(
                    "Login error retrieving history for %s",
                    hide_email(email),
                )
                report_relogin_required(self.hass, login_obj, email)

            except asyncio.CancelledError:
                # Let HA cancellation propagate
                raise
            except Exception:
                history_fetch_failed = True
                # Fallback for truly unexpected errors
                _LOGGER.exception(
                    "Unexpected error retrieving history for %s",
                    hide_email(email),
                )

        if history_fetch_failed:
            raise HomeAssistantError(
                "Unable to retrieve Alexa history for all accounts; "
                "existing records were preserved"
            )

        # Sort and limit entries
        history_data_total.sort(key=lambda x: x["timestamp"], reverse=True)
        history_data_total = history_data_total[:number_of_entries_int]

        # Update the entity's attributes
        state = self.hass.states.get(entity_id)
        if state is not None:
            new_attributes = dict(state.attributes)
            new_attributes["history_records"] = history_data_total
            self.hass.states.async_set(
                entity_id, state.state, new_attributes, state_info=state.state_info
            )
            return True

        _LOGGER.error("Entity %s state not found", entity_id)
        return False

    async def enable_network_discovery(self, call: ServiceCall) -> None:
        """Re-enable network discovery for one or more Alexa accounts."""
        data = call.data or {}
        target_emails: list[str] = data.get(ATTR_EMAIL, [])

        accounts = self._get_accounts()
        self._validate_requested_emails(target_emails, accounts)
        any_matched = False

        for account_key, account_dict in accounts.items():
            email = getattr(account_dict, "email", "")
            if target_emails and email not in target_emails:
                continue

            any_matched = True

            if "should_get_network" not in account_dict:
                _LOGGER.debug(
                    "Account %s has no 'should_get_network' flag; skipping",
                    hide_email(email),
                )
                continue

            account_dict["should_get_network"] = True
            _LOGGER.debug(
                "Re-enabled network discovery for Alexa Media account %s",
                hide_email(email),
            )

        if target_emails and not any_matched:
            _LOGGER.warning(
                "enable_network_discovery called for %s but no matching Alexa Media accounts were found",
                target_emails,
            )

    async def _require_admin(self, call: ServiceCall) -> None:
        """Allow changes to the Alexa account only for administrators."""
        if not (user_id := call.context.user_id):
            return
        user = await self.hass.auth.async_get_user(user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        if not user.is_admin:
            raise Unauthorized(context=call.context)

    async def _smart_home_account(self, call: ServiceCall) -> tuple[str, Any]:
        """Return the email and login of the account a smart-home call targets."""
        email, account = await self._account_for_call(call)
        return email, account["login_obj"]

    async def _account_for_call(self, call: ServiceCall) -> tuple[str, Any]:
        """Return the email and account an account-wide call targets."""
        await self._require_admin(call)
        accounts = self._get_accounts()
        email = call.data.get(ATTR_EMAIL)
        if email is not None:
            # An empty email is a mistake, not a request to pick the account.
            if not email.strip():
                raise ServiceValidationError(
                    "email is empty; set the email of the Alexa account or leave "
                    "it out when only one account is loaded"
                )
            self._validate_requested_emails([email], accounts)
        elif len(accounts) == 1:
            email = next(iter(accounts.values())).email
        else:
            raise ServiceValidationError(
                "Several Alexa Media accounts are loaded; set email to choose one"
            )
        matches = [
            account
            for account in accounts.values()
            if getattr(account, "email", None) == email
        ]
        if len(matches) != 1:
            raise ServiceValidationError(
                f"Multiple Alexa accounts use {email}; the service cannot "
                "choose one by email"
            )
        return email, matches[0]

    async def _smart_home_request(
        self, email: str, login_obj, action: str, request: Callable[..., Any], *args
    ) -> Any:
        """Run an AlexaAPI smart-home request and report its errors."""
        try:
            return await request(login_obj, *args)
        except AlexapyLoginError as err:
            report_relogin_required(self.hass, login_obj, email)
            raise HomeAssistantError(
                f"Unable to {action}: the Alexa login of {hide_email(email)} "
                "expired; reauthenticate the account"
            ) from err
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            TimeoutError,
        ) as err:
            raise HomeAssistantError(
                f"Unable to {action}: Alexa did not respond ({type(err).__name__})"
            ) from err
        except AlexapyError as err:
            raise HomeAssistantError(
                f"Unable to {action}: Alexa returned an error ({type(err).__name__})"
            ) from err
        except MALFORMED_RESPONSE_ERRORS as err:
            raise HomeAssistantError(
                f"Unable to {action}: Alexa returned an unexpected response "
                f"({type(err).__name__})"
            ) from err

    async def _change_smart_home(
        self, call: ServiceCall, action: str, request: Callable[..., Any], *args
    ) -> None:
        """Run a smart-home change and raise if Alexa did not accept it."""
        email, login_obj = await self._smart_home_account(call)
        if not await self._smart_home_request(email, login_obj, action, request, *args):
            hint = "; check the IDs with get_smart_home_groups" if args else ""
            raise HomeAssistantError(f"Alexa did not {action}{hint}")
        _LOGGER.debug("Alexa accepted the request to %s", action)

    def _smart_home_group_lock(self, group_id: str) -> asyncio.Lock:
        """Return the lock that serializes changes to one smart-home group."""
        return self._smart_home_group_locks.setdefault(group_id, asyncio.Lock())

    def _smart_home_create_lock(self, email: str) -> asyncio.Lock:
        """Return the lock that serializes group creation on one account."""
        return self._smart_home_create_locks.setdefault(email, asyncio.Lock())

    async def get_smart_home_groups(self, call: ServiceCall) -> dict[str, Any]:
        """Return the smart-home groups and devices of an Alexa account."""
        email, login_obj = await self._smart_home_account(call)
        action = "read the smart-home groups"
        groups = await self._smart_home_request(
            email, login_obj, action, AlexaAPI.get_appliance_groups
        )
        endpoints = await self._smart_home_request(
            email, login_obj, action, AlexaAPI.get_devices_gql
        )
        if not isinstance(groups, list) or not isinstance(endpoints, list):
            raise HomeAssistantError(
                "Alexa did not return the smart-home groups and devices"
            )
        group_list = [
            smart_home_group(group)
            for group in groups
            if isinstance(group, dict) and group.get("groupId")
        ]
        device_list = [
            device
            for device in (
                smart_home_device(endpoint)
                for endpoint in endpoints
                if isinstance(endpoint, dict)
            )
            if device["endpoint_id"] or device["appliance_id"]
        ]
        group_list.sort(key=lambda group: (group["name"] or "").casefold())
        device_list.sort(key=lambda device: (device["name"] or "").casefold())
        _LOGGER.debug(
            "Read %s smart-home groups and %s devices for %s",
            len(group_list),
            len(device_list),
            hide_email(email),
        )
        return {"groups": group_list, "devices": device_list}

    async def create_smart_home_group(self, call: ServiceCall) -> dict[str, Any]:
        """Create a smart-home group and return it."""
        email, login_obj = await self._smart_home_account(call)
        name = call.data[ATTR_NAME]
        try:
            async with self._smart_home_create_lock(email):
                group = await self._smart_home_request(
                    email,
                    login_obj,
                    f"create the smart-home group {name}",
                    AlexaAPI.create_appliance_group,
                    name,
                    call.data[ATTR_APPLIANCE_IDS],
                )
        except HomeAssistantError as err:
            # The confirmation read runs after the request, so the group may
            # exist even though the call failed. Only an expired login stops
            # the request before it reaches Alexa.
            cause = err.__cause__
            if isinstance(cause, AlexapyLoginError) or not isinstance(
                cause, (AlexapyError, TimeoutError, *MALFORMED_RESPONSE_ERRORS)
            ):
                raise
            raise HomeAssistantError(
                f"{err}; the group may have been created, "
                "check get_smart_home_groups before trying again"
            ) from err.__cause__
        if not isinstance(group, dict) or not group.get("groupId"):
            # The request may have succeeded even though the new group was not
            # found afterwards, so a blind retry could create a duplicate.
            raise HomeAssistantError(
                f"Alexa did not confirm the smart-home group {name}; "
                "check get_smart_home_groups before trying again"
            )
        _LOGGER.debug("Created a smart-home group for %s", hide_email(email))
        return smart_home_group(group)

    async def rename_smart_home_group(self, call: ServiceCall) -> None:
        """Rename a smart-home group and keep its members."""
        # Before the lock: a rejected call must not add an entry to the lock dict.
        await self._require_admin(call)
        group_id = call.data[ATTR_GROUP_ID]
        async with self._smart_home_group_lock(group_id):
            await self._change_smart_home(
                call,
                f"rename the smart-home group {group_id}",
                AlexaAPI.rename_appliance_group,
                group_id,
                call.data[ATTR_NAME],
            )

    async def set_smart_home_group_members(self, call: ServiceCall) -> None:
        """Replace the listed members of a smart-home group.

        AlexaPy keeps members that are not appliance IDs in the group it writes.
        """
        await self._require_admin(call)
        group_id = call.data[ATTR_GROUP_ID]
        async with self._smart_home_group_lock(group_id):
            await self._change_smart_home(
                call,
                f"change the members of the smart-home group {group_id}",
                AlexaAPI.set_appliance_group_members,
                group_id,
                call.data[ATTR_APPLIANCE_IDS],
            )

    async def delete_smart_home_group(self, call: ServiceCall) -> None:
        """Delete a smart-home group but not its devices."""
        group_id = call.data[ATTR_GROUP_ID]
        await self._change_smart_home(
            call,
            f"delete the smart-home group {group_id}",
            AlexaAPI.delete_appliance_group,
            group_id,
        )

    async def rename_smart_home_device(self, call: ServiceCall) -> None:
        """Rename a smart-home device in the Alexa account."""
        endpoint_id = call.data[ATTR_ENDPOINT_ID]
        name = call.data[ATTR_NAME]
        if "_" in name:
            raise ServiceValidationError(
                "Alexa does not accept device names with an underscore"
            )
        await self._change_smart_home(
            call,
            f"rename the smart-home device {endpoint_id}",
            AlexaAPI.set_endpoint_friendly_name,
            endpoint_id,
            name,
        )

    async def set_smart_home_device_enabled(self, call: ServiceCall) -> None:
        """Enable or disable a smart-home device in the Alexa account."""
        endpoint_id = call.data[ATTR_ENDPOINT_ID]
        enabled = call.data[ATTR_ENABLED]
        await self._change_smart_home(
            call,
            f"{'enable' if enabled else 'disable'} the smart-home device {endpoint_id}",
            AlexaAPI.set_endpoint_enabled,
            endpoint_id,
            enabled,
        )

    async def forget_smart_home_device(self, call: ServiceCall) -> None:
        """Remove a smart-home device from the Alexa account."""
        endpoint_id = call.data[ATTR_ENDPOINT_ID]
        await self._change_smart_home(
            call,
            f"forget the smart-home device {endpoint_id}",
            AlexaAPI.forget_endpoint,
            endpoint_id,
        )

    async def discover_smart_home_devices(self, call: ServiceCall) -> None:
        """Ask Alexa to search for new smart-home devices."""
        await self._change_smart_home(
            call,
            "start a smart-home device search",
            AlexaAPI.discover_appliances,
        )

    async def _list_account(self, call: ServiceCall) -> tuple[str, Any, str | None]:
        """Return the email, account and list ID a list call targets.

        The list ID is None for calls that do not target a list.
        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        if entity_id is None:
            email, account = await self._account_for_call(call)
            list_id = call.data.get(ATTR_LIST_ID)
        else:
            await self._require_admin(call)
            email, account, list_id = self._list_of_entity(
                entity_id, call.data.get(ATTR_EMAIL)
            )
        config_entry = account.get("config_entry")
        if config_entry is not None and not config_entry_option(
            config_entry, CONF_INCLUDE_ALEXA_LISTS, DEFAULT_INCLUDE_ALEXA_LISTS
        ):
            raise ServiceValidationError(
                "Alexa lists are turned off in the options of this account"
            )
        # The list helpers live in todo.py, which imports this package's
        # __init__ (and so this module); they are imported where they are used.
        from .todo import _has_list_api  # pylint: disable=import-outside-toplevel

        if not _has_list_api(account["login_obj"].url):
            raise ServiceValidationError(
                "Alexa lists are not available for the Amazon domain of this account"
            )
        return email, account, list_id

    def _list_of_entity(
        self, entity_id: str, email: str | None
    ) -> tuple[str, Any, str]:
        """Return the email, account and list ID of an Alexa to-do list entity."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.platform != DOMAIN or entry.domain != "todo":
            raise ServiceValidationError(
                f"{entity_id} is not an Alexa list of Alexa Media Player"
            )
        # Same form as todo._unique_id: "<entry id>_list_<list id>".
        prefix = f"{entry.config_entry_id}_list_"
        if not entry.unique_id.startswith(prefix):
            raise ServiceValidationError(
                f"{entity_id} is not an Alexa list of Alexa Media Player"
            )
        matches = [
            account
            for account in self._get_accounts().values()
            if getattr(account.get("config_entry"), "entry_id", None)
            == entry.config_entry_id
        ]
        if not matches:
            raise ServiceValidationError(
                f"The Alexa account of {entity_id} is not loaded"
            )
        account = matches[0]
        account_email = getattr(account, "email", None)
        if email is not None and email != account_email:
            raise ServiceValidationError(
                f"{entity_id} belongs to another Alexa account than the email set"
            )
        return account_email, account, entry.unique_id.removeprefix(prefix)

    async def _list_request(
        self,
        email: str,
        account: Any,
        action: str,
        request: Callable[..., Any],
        *args,
        **kwargs,
    ) -> Any:
        """Run an AlexaAPI list request and report its errors.

        The list API needs the OAuth access token of the login. A refused
        token is renewed when it can be, and a relogin is asked for only when
        it cannot: by the list coordinator of the account, or here when the
        account has none. Without a coordinator, a token that has run out
        is renewed before the request, since AlexaPy refuses it without
        sending anything. A request the list API refused is not repeated: a
        create or delete whose answer was lost would run twice.
        """
        # pylint: disable=import-outside-toplevel
        from .todo import ACCOUNT_KEY, _access_token_usable, async_renew_refused_token

        login_obj = account["login_obj"]
        coordinator = account.get(ACCOUNT_KEY)
        # A renewal that failed before the request is not tried again after it.
        renewal_failed = False
        if coordinator is None and not _access_token_usable(login_obj):
            renewal_failed = not await async_renew_refused_token(
                login_obj, getattr(login_obj, "access_token", None)
            )
        rejected = getattr(login_obj, "access_token", None)
        try:
            return await request(login_obj, *args, **kwargs)
        except AlexapyLoginError as err:
            if coordinator is not None:
                await coordinator.async_report_login_error(login_obj)
            elif (
                (
                    renewal_failed
                    or not await async_renew_refused_token(login_obj, rejected)
                )
                # A reauthentication may have replaced the login meanwhile;
                # reporting the old one would reset the replacement.
                and account.get("login_obj") is login_obj
            ):
                report_relogin_required(self.hass, login_obj, email)
            raise HomeAssistantError(
                f"Unable to {action}: Alexa refused the login of "
                f"{hide_email(email)}; try again, and reauthenticate the "
                "account if it keeps failing"
            ) from err
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            TimeoutError,
            ClientError,
        ) as err:
            raise HomeAssistantError(
                f"Unable to {action}: Alexa did not respond ({type(err).__name__})"
            ) from err
        except (AlexapyError, ValueError) as err:
            raise HomeAssistantError(
                f"Unable to {action}: Alexa returned an error ({type(err).__name__})"
            ) from err

    async def _refresh_lists(self, account: Any) -> None:
        """Read the lists again, so the to-do entities follow the change."""
        from .todo import ACCOUNT_KEY  # pylint: disable=import-outside-toplevel

        coordinator = account.get(ACCOUNT_KEY)
        if coordinator is not None and not coordinator.unsupported:
            await coordinator.async_refresh()

    async def _custom_list(
        self, email: str, account: Any, list_id: str, action: str
    ) -> dict[str, Any]:
        """Read a list again for its current version; refuse built-in lists."""
        envelope = await self._list_request(
            email, account, action, AlexaAPI.get_list, list_id
        )
        record = envelope.get("listInfo") if isinstance(envelope, dict) else None
        if not isinstance(record, dict):
            raise HomeAssistantError(
                f"Unable to {action}: Alexa did not return the list; check the "
                "ID with get_lists"
            )
        if record.get("listType") in BUILT_IN_LIST_TYPES:
            raise ServiceValidationError(
                "Alexa does not allow the shopping list or the to-do list to be "
                "renamed, archived or deleted"
            )
        version = record.get("version")
        if (
            isinstance(version, bool)
            or not isinstance(version, (str, int))
            or (isinstance(version, str) and not version.strip())
        ):
            raise HomeAssistantError(
                f"Unable to {action}: Alexa returned the list without a version"
            )
        return record

    async def get_lists(self, call: ServiceCall) -> dict[str, Any]:
        """Return the lists of an Alexa account, archived ones included."""
        from .todo import _unique_id  # pylint: disable=import-outside-toplevel

        email, account, _ = await self._list_account(call)
        records = await self._list_request(
            email, account, "read the lists", AlexaAPI.get_lists
        )
        if not isinstance(records, list):
            raise HomeAssistantError("Alexa did not return the lists")
        registry = er.async_get(self.hass)
        config_entry = account.get("config_entry")
        lists = []
        for record in records:
            if not isinstance(record, dict) or not record.get("listId"):
                continue
            list_id = record["listId"]
            lists.append(
                {
                    "list_id": list_id,
                    "name": record.get("listName") or None,
                    "type": record.get("listType") or None,
                    "archived": record.get("listStatus") == "ARCHIVED",
                    "entity_id": (
                        registry.async_get_entity_id(
                            "todo", DOMAIN, _unique_id(config_entry, list_id)
                        )
                        if config_entry is not None
                        else None
                    ),
                }
            )
        _LOGGER.debug("Read %s lists for %s", len(lists), hide_email(email))
        return {"lists": lists}

    async def create_list(self, call: ServiceCall) -> dict[str, Any]:
        """Create a custom Alexa list and return its ID."""
        email, account, _ = await self._list_account(call)
        name = call.data[ATTR_NAME]
        action = f"create the list {name}"
        try:
            envelope = await self._list_request(
                email, account, action, AlexaAPI.create_list, name
            )
        except HomeAssistantError as err:
            # The request may have reached Alexa before the error. Only a
            # refused login stops it before it is sent.
            if isinstance(err.__cause__, AlexapyLoginError):
                raise
            raise HomeAssistantError(
                f"{err}; the list may have been created, check get_lists "
                "before trying again"
            ) from err.__cause__
        record = envelope.get("listInfo") if isinstance(envelope, dict) else None
        if not isinstance(record, dict) or not record.get("listId"):
            raise HomeAssistantError(
                f"Alexa did not confirm the list {name}; check get_lists "
                "before trying again"
            )
        await self._refresh_lists(account)
        _LOGGER.debug("Created an Alexa list for %s", hide_email(email))
        return {"list_id": record["listId"], "name": record.get("listName") or name}

    async def _change_list(
        self,
        call: ServiceCall,
        verb: str,
        *,
        name: str | None = None,
        archived: bool | None = None,
    ) -> None:
        """Rename, archive or restore one custom Alexa list."""
        email, account, list_id = await self._list_account(call)
        action = f"{verb} the list {list_id}"
        record = await self._custom_list(email, account, list_id, action)
        if name is not None and record.get("listName") == name:
            name = None
        if archived is not None and archived == (
            record.get("listStatus") == "ARCHIVED"
        ):
            archived = None
        if name is None and archived is None:
            # A retry after a change whose answer was lost lands here: read
            # the lists, so the entity shows the change.
            _LOGGER.debug("The Alexa list %s needs no change", list_id)
            await self._refresh_lists(account)
            return
        result = await self._list_request(
            email,
            account,
            action,
            AlexaAPI.update_list,
            list_id,
            record["version"],
            name=name,
            archived=archived,
        )
        if not result:
            raise HomeAssistantError(
                f"Alexa did not {action}; it may have changed in the meantime, "
                "try again"
            )
        await self._refresh_lists(account)

    async def rename_list(self, call: ServiceCall) -> None:
        """Rename a custom Alexa list."""
        await self._change_list(call, "rename", name=call.data[ATTR_NAME])

    async def archive_list(self, call: ServiceCall) -> None:
        """Archive a custom Alexa list, or restore an archived one."""
        archived = call.data[ATTR_ARCHIVED]
        await self._change_list(
            call, "archive" if archived else "restore", archived=archived
        )

    async def delete_list(self, call: ServiceCall) -> None:
        """Delete a custom Alexa list and the entities of the list."""
        from .todo import _unique_id  # pylint: disable=import-outside-toplevel

        email, account, list_id = await self._list_account(call)
        action = f"delete the list {list_id}"
        config_entry = account.get("config_entry")
        registry = er.async_get(self.hass)

        unique_ids = []
        if config_entry is not None:
            unique_id = _unique_id(config_entry, list_id)
            # The list's "last read" sensor goes with it.
            unique_ids = [("todo", unique_id), ("sensor", f"{unique_id}_last_read")]

        def _entity_id(platform: str, unique_id: str) -> str | None:
            return registry.async_get_entity_id(platform, DOMAIN, unique_id)

        def _has_entities() -> bool:
            return any(_entity_id(*target) is not None for target in unique_ids)

        def _remove_entities() -> None:
            # Looked up one at a time, with no await before the removal: during
            # a request an entity may be renamed, its old ID taken by another
            # one, or removed by an overlapping retry.
            for target in unique_ids:
                if (entity_id := _entity_id(*target)) is not None:
                    registry.async_remove(entity_id)

        # An overlapping retry may remove them before this one reads the list.
        had_entities = _has_entities()

        try:
            record = await self._custom_list(email, account, list_id, action)
        except ServiceValidationError:
            raise
        except HomeAssistantError:
            # A retry after a delete whose answer was lost: the list is gone
            # but its entity is left. Remove the entity only when a complete
            # read of the lists confirms the list is gone.
            if not (had_entities or _has_entities()) or not await self._list_is_gone(
                email, account, list_id
            ):
                raise
            _remove_entities()
            await self._refresh_lists(account)
            _LOGGER.debug("Removed the entities of a deleted Alexa list")
            return
        if not await self._list_request(
            email, account, action, AlexaAPI.delete_list, list_id, record["version"]
        ):
            raise HomeAssistantError(
                f"Alexa did not {action}; it may have changed in the meantime, "
                "try again"
            )
        await self._refresh_lists(account)
        _remove_entities()
        _LOGGER.debug("Deleted an Alexa list for %s", hide_email(email))

    async def _list_is_gone(self, email: str, account: Any, list_id: str) -> bool:
        """Return whether a complete read of the lists lacks the list."""
        try:
            records = await self._list_request(
                email, account, "read the lists", AlexaAPI.get_lists
            )
        except HomeAssistantError:
            return False
        return isinstance(records, list) and all(
            not isinstance(record, dict) or record.get("listId") != list_id
            for record in records
        )
