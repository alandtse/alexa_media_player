"""
Alexa Services.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
import datetime
import logging
from time import monotonic
from typing import Any, Callable

from aiohttp import ClientError
from alexapy import AlexaAPI, AlexapyLoginError, hide_email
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
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util, slugify
import voluptuous as vol

from .const import (
    ATTR_ALARM_ID,
    ATTR_APPLIANCE_IDS,
    ATTR_CHILD,
    ATTR_DAYS,
    ATTR_EMAIL,
    ATTR_ENABLED,
    ATTR_ENDPOINT_ID,
    ATTR_ENTITY_ID,
    ATTR_GROUP_ID,
    ATTR_NAME,
    ATTR_NUM_ENTRIES,
    ATTR_TIME,
    DOMAIN,
    RECURRING_PATTERN_ISO_SET,
    SERVICE_AMAZON_KIDS_DISABLE,
    SERVICE_AMAZON_KIDS_ENABLE,
    SERVICE_CREATE_ALARM,
    SERVICE_CREATE_SMART_HOME_GROUP,
    SERVICE_DELETE_ALARM,
    SERVICE_DELETE_SMART_HOME_GROUP,
    SERVICE_DISABLE_ALARM,
    SERVICE_DISCOVER_SMART_HOME_DEVICES,
    SERVICE_ENABLE_ALARM,
    SERVICE_ENABLE_NETWORK_DISCOVERY,
    SERVICE_FORCE_LOGOUT,
    SERVICE_FORGET_SMART_HOME_DEVICE,
    SERVICE_GET_HISTORY_RECORDS,
    SERVICE_GET_SMART_HOME_GROUPS,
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
    get_account_or_none,
    iter_account_runtime_data,
    iter_accounts,
    report_relogin_required,
    safe_get,
)

_LOGGER = logging.getLogger(__name__)

_ALARM_MIN_LEAD_SECONDS = 5 * 60
_CANCEL_ATTEMPT_SECONDS = 60
_CANCEL_RETRY_SECONDS = 1
_CANCEL_RESERVE_SECONDS = 2 * _CANCEL_ATTEMPT_SECONDS + _CANCEL_RETRY_SECONDS
_NOTIFICATION_COOLDOWN_SECONDS = 10

# AlexaPy raises these when an entry of a response is not what it expects, such
# as null instead of a smart-home group.
MALFORMED_RESPONSE_ERRORS = (AttributeError, TypeError)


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
LIST_ALARMS_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id})


def local_alarm_time(value):
    """Alarm times are wall clock values in the Echo timezone."""
    clock = cv.time(value)
    if clock.tzinfo is not None:
        raise vol.Invalid("Use a local alarm time without a timezone")
    return clock.replace(microsecond=0)


CREATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_TIME): local_alarm_time,
        vol.Optional(ATTR_DAYS, default=[]): vol.All(
            cv.ensure_list, [vol.In(ALARM_DAY_OPTIONS)]
        ),
        vol.Optional("alarm_type", default="default"): vol.In(MUSIC_ALARM_TYPES),
        vol.Optional("music_provider"): cv.string,
        vol.Optional("music_entity"): cv.string,
    }
)
UPDATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_ALARM_ID): cv.string,
        vol.Required(ATTR_TIME): local_alarm_time,
        vol.Optional(ATTR_DAYS): vol.All(cv.ensure_list, [vol.In(ALARM_DAY_OPTIONS)]),
    }
)
ALARM_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_ALARM_ID): cv.string,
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
    alarm_time = alarm_time.replace(microsecond=0)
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


_UNCERTAIN_EDIT_GRACE = 60
_REVERTED_EDIT_GRACE = 5 * 60


class AlarmRefused(HomeAssistantError):
    """AlexaPy returned False without an HTTP status."""


def next_alarm_read(account):
    """Order provider observations by request start across all account readers."""
    sequence = account.get("alarm_read_sequence", 0) + 1
    account["alarm_read_sequence"] = sequence
    return sequence


def valid_alarm_id(value):
    """Only compare persistent identities when Alexa supplied a usable ID."""
    return (isinstance(value, str) and bool(value.strip())) or (
        isinstance(value, int) and not isinstance(value, bool)
    )


def valid_alarm_clock(value):
    """Only accept local clock readings from the notification service."""
    try:
        return (
            isinstance(value, str)
            and ":" in value
            and datetime.time.fromisoformat(value).tzinfo is None
        )
    except ValueError:
        return False


def alarm_schedule(alarm):
    """Compare local clock, normalized days and one-off date, excluding versions."""
    rule = alarm_recurrence(alarm_days(alarm))
    return (
        datetime.time.fromisoformat(alarm["originalTime"]).isoformat(
            timespec="seconds"
        ),
        rule,
        (
            datetime.date.fromisoformat(alarm.get("originalDate")).isoformat()
            if not rule
            else None
        ),
    )


@dataclass
class AlarmExpectation:
    """An old schedule can reappear with a newer dismissal version."""

    alarm_id: str | None
    original: tuple
    requested: tuple
    retry_after: float | None = None
    observed_original: bool = False
    restored_at: float | None = None
    observed_on: int = 0
    activation_version: str | None = None
    compensating_enable: bool = False
    edit_acknowledged: bool = False
    observed_correction: tuple | None = None

    def accepts_index_schedule(self, schedule):
        """Require repeated evidence for an unexpected change after success."""
        if not self.edit_acknowledged or schedule in (self.requested, self.original):
            self.observed_correction = None
            return True
        repeated = self.observed_correction == schedule
        self.observed_correction = schedule
        return (
            repeated
            and self.retry_after is not None
            and monotonic() >= self.retry_after
        )

    def hold_off(self, alarm, read_id):
        """Suppress the intermediate ON until OFF or repeated later ON reads."""
        if self.restored_at is None or alarm.get("id") != self.alarm_id:
            return False
        if alarm.get("status") == "OFF":
            if self.compensating_enable:
                try:
                    stale = int(alarm.get("version")) <= int(self.activation_version)
                except (TypeError, ValueError, OverflowError):
                    stale = True
                if stale and monotonic() < self.restored_at + _UNCERTAIN_EDIT_GRACE:
                    return False
            if self.settled(alarm):
                self.restored_at = None
            return False
        if alarm.get("status") != "ON":
            return False
        if self.compensating_enable:
            try:
                self.activation_version = max(
                    int(alarm.get("version")), int(self.activation_version or 0)
                )
            except (ValueError, TypeError, OverflowError):
                pass
        # Multiple rows in one response are a single observation.
        if read_id <= self.observed_on:
            return True
        if self.observed_on and monotonic() >= self.restored_at + _UNCERTAIN_EDIT_GRACE:
            self.restored_at = None
            return False
        # A held ON is still an observation of the original schedule.
        # Count it now so both recovery checks can finish on the second read.
        self.settled(alarm)
        self.observed_on = read_id
        return True

    def settled(self, alarm):
        """Require a schedule change, or repeated reads after a negative response."""
        if alarm.get("id") != self.alarm_id:
            return True
        if not valid_alarm_clock(alarm.get("originalTime")):
            return False
        try:
            current = alarm_schedule(alarm)
        except (TypeError, ValueError, AttributeError):
            return False
        if current == self.requested or current != self.original:
            return True
        if self.retry_after is None:
            return False
        confirmed = self.observed_original and monotonic() >= self.retry_after
        self.observed_original = True
        return confirmed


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
    when = datetime.datetime.combine(
        max(start or now.date(), now.date()), alarm_time.replace(microsecond=0)
    )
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
)


class AlexaMediaServices:
    def __init__(
        self,
        hass: HomeAssistant,
        functions: dict[str, Callable[..., Any]] | None = None,
    ):
        self.hass = hass
        self._functions = functions if functions is not None else {}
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

    def _resolve_alarm_device(self, entity_id):
        """Resolve a media_player entity_id to (login_obj, serial, device_type, time_zone)."""
        login_obj, serial, device_type = self._resolve_device(entity_id)
        if not login_obj:
            raise ServiceValidationError(f"{entity_id} is not an Alexa Media device")
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        return login_obj, serial, device_type, self._echo_timezone(account, serial)

    @staticmethod
    def _echo_timezone(account, serial):
        """Read the preference for the already authorized Echo."""
        time_zone_id = safe_get(
            account,
            ["devices", "media_player", serial, "timeZoneId"],
        )
        time_zone = None
        if time_zone_id:
            try:
                if not isinstance(time_zone_id, str):
                    raise ValueError
                time_zone = dt_util.get_time_zone(time_zone_id)
            except ValueError as err:
                raise ServiceValidationError("Invalid Echo timezone") from err
        return time_zone

    def _resolve_alarm(self, entity_id, alarm_id):
        """Resolve a media_player entity_id and alarm id to (login_obj, serial, alarm, time_zone)."""
        login_obj, serial, _, time_zone = self._resolve_alarm_device(entity_id)
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        alarms = safe_get(account, ["notifications", serial, "Alarm"], {})
        matches = []
        for index, alarm in alarms.items():
            if isinstance(alarm.get("id"), (str, int)) and (
                serial,
                alarm.get("id"),
            ) in account.get("deleted_alarms", {}):
                continue
            by_id = alarm_id == alarm.get("id") or (
                type(alarm.get("id")) is int and str(alarm["id"]) == alarm_id
            )
            if by_id and (serial, index) in account.get("unverified_alarm_ids", {}):
                raise ServiceValidationError(
                    "Alexa has not confirmed this alarm ID. Refresh the list and retry."
                )
            if by_id or alarm_id == index:
                matches.append(alarm)
        if len(matches) == 1:
            return login_obj, serial, matches[0], time_zone
        if matches:
            raise ServiceValidationError("Ambiguous alarm identifier")
        raise ServiceValidationError(f"Alarm {alarm_id} not found on {entity_id}")

    async def _change_alarm(
        self, request, login_obj, serial, entity_id, service, *, alarm_index=None
    ) -> bool:
        """Send an alarm change and refresh the alarm list, or raise if it failed."""
        success = None
        login_failed = False
        try:
            success = await request
        except AlexapyLoginError as err:
            login_failed = True
            if not await login_obj.test_loggedin():
                report_relogin_required(self.hass, login_obj, login_obj.email)
            raise HomeAssistantError(
                f"Alexa login failed during {service} for {entity_id}"
            ) from err
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            TimeoutError,
            ClientError,
        ) as err:
            raise HomeAssistantError(
                f"Couldn't reach Amazon for {service} on {entity_id}"
            ) from err
        finally:
            # Amazon may apply an edit even if its response never arrives.
            # Queue the refresh before releasing the alarm's write lock.
            schedule_refresh = self._functions.get("schedule_notifications_refresh")
            uncertain = service == "update_alarm" or (
                service in (SERVICE_ENABLE_ALARM, SERVICE_DISABLE_ALARM)
                and not login_failed
            )
            if (
                service != "update_alarm_restore_disabled"
                and (success or uncertain)
                and callable(schedule_refresh)
            ):
                schedule_refresh(
                    self.hass,
                    login_obj.email,
                    device_serial=serial,
                    reason=service,
                    alarm_index=alarm_index,
                    url=getattr(login_obj, "url", None),
                )
        if not success:
            raise AlarmRefused(f"Amazon refused {service} for {entity_id}")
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

    async def create_alarm(self, call: ServiceCall) -> bool:
        """Create an alarm on a device.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_TIME {time} -- Time the alarm rings.
            call.ATTR_DAYS {list[str]} -- Days to repeat on, empty for a one-off.

        """
        entity_id = call.data.get(ATTR_ENTITY_ID)
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        days = call.data.get(ATTR_DAYS)
        alarm_type = call.data.get("alarm_type", "default")
        music_provider = call.data.get("music_provider")
        music_entity = call.data.get("music_entity")
        if alarm_type == "music":
            if not music_provider or not music_entity:
                raise ServiceValidationError(
                    "Music alarms require both music_provider and music_entity"
                )
        elif music_provider or music_entity:
            raise ServiceValidationError("Music parameters require alarm_type: music")
        login_obj, serial, device_type, time_zone = self._resolve_alarm_device(
            entity_id
        )
        alarm_when, alarm_repeat = resolve_alarm_schedule(
            call.data.get(ATTR_TIME), days, time_zone
        )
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
        return await self._change_alarm(
            AlexaAPI.create_alarm(
                login_obj,
                serial,
                device_type,
                alarm_when,
                alarm_repeat,
                f"MUSIC-{music_alarm_id}" if alarm_type == "music" else None,
            ),
            login_obj,
            serial,
            entity_id,
            SERVICE_CREATE_ALARM,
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

    @staticmethod
    def _require_alarm_identity(account, key, alarm, *, schedule_only=False):
        """Check the evidence needed by the endpoint, regardless of selector."""
        marker = account.get("unverified_alarm_ids", {}).get(key)
        if marker is None:
            return
        # Enable and skip address an index. They can use a schedule confirmed
        # at that index, but never one older than the latest ID-less row.
        if (
            schedule_only
            and key not in account.get("omitted_alarm_keys", set())
            and account.get("confirmed_alarm_schedules", {}).get(key) == marker
            and marker[0] == alarm.get("id")
        ):
            return
        raise ServiceValidationError(
            "Alexa has not confirmed this alarm ID. Wait for the list to refresh."
        )

    @asynccontextmanager
    async def _alarm_write(
        self,
        call: ServiceCall,
        *,
        needs_schedule: bool = True,
        require_fresh_list: bool = True,
        deleting: bool = False,
    ):
        """Coordinate writes with the account-wide notification snapshot."""
        entity_id = call.data[ATTR_ENTITY_ID]
        await self._check_entity_permissions(call, (entity_id,), POLICY_CONTROL)
        resolved = self._resolve_alarm(entity_id, call.data[ATTR_ALARM_ID])
        login, serial, alarm, _ = resolved
        account = get_account_or_none(
            self.hass, login.email, getattr(login, "url", None)
        )
        if not account:
            raise ServiceValidationError("Alexa account is unavailable")
        if needs_schedule and account.get("display_reload_scheduled"):
            raise HomeAssistantError("Display reload pending. Retry shortly.")
        writes = account.setdefault("alarm_writes", {})
        index = alarm.get("notificationIndex")
        if not isinstance(index, str) or not index:
            raise ServiceValidationError("Alarm has no notification index")
        key = (serial, index)
        if (
            not needs_schedule
            and not deleting
            and (
                (
                    "reported_alarm_keys" in account
                    and key not in account["reported_alarm_keys"]
                )
                or key in account.get("alarm_replacements", {})
            )
        ):
            raise ServiceValidationError(
                "Alexa has not confirmed this alarm index. Wait for a refresh and retry."
            )
        if deleting:
            # AlexaPy deletes by ID even when the caller supplied an index.
            if not valid_alarm_id(alarm.get("id")):
                raise ServiceValidationError("Deleting requires a stable alarm ID.")
            self._require_alarm_identity(account, key, alarm)
        if key in writes:
            if not needs_schedule:
                # A cancellation must be sent immediately, even during preflight.
                operation = writes[key]
                if not deleting:
                    operation["cancel"] = True
                operation["active"] += 1
                try:
                    yield entity_id, resolved, account, operation
                finally:
                    operation["active"] -= 1
                    if not operation["active"]:
                        writes.pop(key)
                return
            raise HomeAssistantError(
                "Another alarm change is in progress. Retry shortly."
            )
        operation = writes[key] = {
            "cancel": False,
            "active": 1,
            "alarm_id": alarm.get("id"),
        }
        protected = account.setdefault("alarm_updates", set())
        try:
            if needs_schedule:
                task = account.get("notifications_refresh_task")
                pending = account["notifications_pending"] | account.get(
                    "notifications_fetching", set()
                )
                if key in account.get("unsettled_edits", set()) or (
                    require_fresh_list
                    and (serial in pending or "*" in pending)
                    and key not in account.get("confirmed_partial_alarms", set())
                ):
                    if not task or task.done():
                        schedule = account.get("schedule_notifications_refresh")
                        if callable(schedule):
                            schedule(
                                self.hass, login.email, serial, "update_alarm_retry"
                            )
                    raise HomeAssistantError(
                        "Check the schedule in Alexa. Wait for the alarm list to refresh and retry."
                    )
                self._require_alarm_identity(
                    account, key, alarm, schedule_only=not require_fresh_list
                )
            yield entity_id, resolved, account, operation
        finally:
            operation["active"] -= 1
            if not operation["active"]:
                writes.pop(key)
            protected.discard(key)

    @staticmethod
    def _alarm_rows(records, serial, index):
        """Check the entire slot, including changes between alarm types."""
        if not isinstance(records, list):
            return []
        return [
            row
            for row in records
            if isinstance(row, dict)
            and row.get("deviceSerialNumber") == serial
            and row.get("notificationIndex") == index
            and row.get("type") in ("Alarm", "MusicAlarm")
        ]

    async def _read_alarm_list(self, login, account, target):
        """Guard concurrent writes independently of publishing a snapshot."""
        writes = account.get("alarm_writes", {})
        pending = list(writes.items())
        snapshot = account.get("notifications")
        read_id = next_alarm_read(account)
        records = await AlexaAPI.get_notifications(login)
        if isinstance(records, list):
            deleted = account.get("deleted_alarms", {})
            if deleted:
                records = [
                    row
                    for row in records
                    if not (
                        isinstance(row, dict)
                        and row.get("type") in ("Alarm", "MusicAlarm")
                        and isinstance(row.get("deviceSerialNumber"), str)
                        and valid_alarm_id(row.get("id"))
                        and (row["deviceSerialNumber"], row["id"]) in deleted
                    )
                ]
            guard = account.get("guard_alarm_replacements")
            if callable(guard):
                guard(records, snapshot, read_id)
            for key, operation in pending:
                if key == target or writes.get(key) is not operation:
                    continue
                # A pending push may prevent publishing this read. It does
                # not make an index safe to use after seeing a different ID.
                for row in self._alarm_rows(records, *key):
                    if not valid_alarm_id(row.get("id")):
                        operation["recheck"] = operation.get("recheck", 0) + 1
                        operation["recheck_read"] = max(
                            read_id, operation.get("recheck_read", 0)
                        )
                        try:
                            version = int(row.get("version"))
                        except (TypeError, ValueError, OverflowError):
                            continue
                        operation["floor"] = max(
                            version, operation.get("floor", version)
                        )
                    elif not callable(guard) and (
                        not valid_alarm_id(operation.get("alarm_id"))
                        or row["id"] != operation["alarm_id"]
                    ):
                        operation["replaced"] = True
                        break
        return records, read_id

    async def _confirm_restore_target(self, login, key, alarm, budget, account):
        """Only a fresh, unambiguous activation can justify a deferred OFF."""
        try:
            async with asyncio.timeout(budget):
                for attempt in range(2):
                    records, read_id = await self._read_alarm_list(login, account, key)
                    if records is None:
                        await asyncio.sleep(_NOTIFICATION_COOLDOWN_SECONDS)
                        records, read_id = await self._read_alarm_list(
                            login, account, key
                        )
                    operation = account["alarm_writes"].get(key, {})
                    if (
                        operation.get("replaced")
                        or operation.get("deleted")
                        or operation.get("missing")
                    ):
                        return False
                    if read_id >= max(
                        account.get("alarm_uncertainty_reads", {}).get(key, 0),
                        operation.get("recheck_read", 0),
                    ):
                        break
                    # A later read lost the identity. Retry once inside the
                    # same deadline, never relying on the earlier response.
                    if attempt:
                        return False
        except (
            AlexapyConnectionError,
            AlexapyLoginError,
            AlexapyTooManyRequestsError,
            TimeoutError,
            ClientError,
        ):
            return False
        targets = self._alarm_rows(records, *key)
        if len(targets) != 1:
            return False
        row = targets[0]
        if (
            not valid_alarm_id(row.get("id"))
            or row.get("id") != alarm.get("id")
            or row.get("type") != alarm.get("type")
            or row.get("status") not in ("ON", "SNOOZED")
        ):
            return False
        try:
            floor = account["alarm_writes"].get(key, {}).get("floor")
            if floor is not None and int(row.get("version")) < floor:
                return False
            for source in ("unverified_alarm_ids", "confirmed_alarm_schedules"):
                marker = account.get(source, {}).get(key)
                if marker and (
                    marker[0] != row["id"]
                    or (marker[1] is not None and int(row.get("version")) < marker[1])
                ):
                    return False
            return alarm.get("version") is None or int(row.get("version")) > int(
                alarm["version"]
            )
        except (ValueError, TypeError, OverflowError):
            return False

    async def _verify_alarm(self, login, serial, alarm):
        """Refuse to overwrite changes already visible to AlexaPy."""
        account = get_account_or_none(
            self.hass, login.email, getattr(login, "url", None)
        )
        if not account:
            raise HomeAssistantError("Alexa account is unavailable")
        generation = account.get("notifications_generation", 0)
        snapshot = account.get("notifications")
        try:
            records, read_id = await self._read_alarm_list(
                login, account, (serial, alarm["notificationIndex"])
            )
            if records is None:
                # AlexaPy suppresses reads for ten seconds after any attempt.
                await asyncio.sleep(_NOTIFICATION_COOLDOWN_SECONDS)
                records, read_id = await self._read_alarm_list(
                    login, account, (serial, alarm["notificationIndex"])
                )
        except AlexapyLoginError as err:
            if not await login.test_loggedin():
                report_relogin_required(self.hass, login, login.email)
            raise HomeAssistantError(
                "Alexa login failed while checking the alarm"
            ) from err
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            TimeoutError,
            ClientError,
        ) as err:
            raise HomeAssistantError("Could not verify the alarm with Amazon") from err
        if not isinstance(records, list):
            raise HomeAssistantError("Could not verify the alarm. Retry shortly.")
        account = get_account_or_none(
            self.hass, login.email, getattr(login, "url", None)
        )
        if not account or (
            (
                account["notifications_pending"]
                | account.get("notifications_fetching", set())
            ).intersection({serial, "*"})
            and (serial, alarm["notificationIndex"])
            not in account.get("confirmed_partial_alarms", set())
        ):
            raise HomeAssistantError("Wait for the alarm list to refresh and retry")
        targets = self._alarm_rows(records, serial, alarm["notificationIndex"])
        publish = account.get("publish_alarm_cancellations")
        if (
            callable(publish)
            and snapshot is account.get("notifications")
            and generation == account.get("notifications_generation", 0)
        ):
            publish(
                records,
                account["notifications_pending"]
                | account.get("notifications_fetching", set())
                | (
                    {(serial, alarm["notificationIndex"])}
                    if len(targets) > 1
                    else set()
                ),
                preflight=True,
                read_id=read_id,
            )
        fields = (
            "id",
            "status",
            "version",
            "originalDate",
            "originalTime",
            "recurringPattern",
            "rRuleData",
            "musicAlarmId",
            "musicEntity",
            "sound",
        )
        missing_id = any(not valid_alarm_id(row.get("id")) for row in targets)
        if (
            targets
            and not missing_id
            and all(
                row.get("type") == alarm.get("type")
                and all(row.get(field) == alarm.get(field) for field in fields)
                for row in targets
            )
        ):
            return
        schedule = self._functions.get("schedule_notifications_refresh")
        if callable(schedule):
            schedule(
                self.hass,
                login.email,
                device_serial=serial,
                reason="alarm_changed",
                alarm_index=alarm["notificationIndex"],
                url=getattr(login, "url", None),
            )
        if missing_id:
            raise HomeAssistantError(
                "Alexa did not confirm the alarm ID. Wait for the ID to return before editing."
            )
        raise HomeAssistantError(
            "The alarm changed or was deleted. Refresh the list and retry."
        )

    async def update_alarm(self, call: ServiceCall) -> bool:
        """Change an alarm's schedule and restore its original activation state."""
        async with self._alarm_write(call) as (entity_id, resolved, owner, operation):
            return await self._update_alarm_schedule(
                call, entity_id, resolved, owner, operation
            )

    async def _update_alarm_schedule(
        self, call: ServiceCall, entity_id: str, resolved, owner, operation
    ) -> bool:
        """Edit the resolved alarm while holding the alarm write lock."""
        login_obj, serial, alarm, time_zone = resolved
        index = alarm["notificationIndex"]
        if not valid_alarm_id(alarm.get("id")):
            raise ServiceValidationError(
                "Editing requires a stable alarm ID from Alexa."
            )
        if alarm.get("status") not in ("ON", "OFF"):
            raise ServiceValidationError("Alarm is neither active nor disabled")
        if alarm.get("recurringPattern") == "P1M":
            raise ServiceValidationError("Monthly alarms cannot be edited.")
        disabled = alarm["status"] == "OFF"
        if time_zone is None:
            raise ServiceValidationError(
                "The Echo's timezone is unavailable. Check the Echo's timezone "
                "settings before editing an alarm."
            )
        if not valid_alarm_clock(alarm.get("originalTime")):
            raise ServiceValidationError("Invalid original alarm time")
        try:
            original = alarm_schedule(alarm)
        except (TypeError, ValueError, AttributeError) as err:
            raise ServiceValidationError(
                "Invalid original date or alarm schedule"
            ) from err
        days = call.data.get(ATTR_DAYS)
        if days is None:
            days = alarm_days(alarm)
            if alarm.get("recurringPattern") and not days:
                raise ServiceValidationError("Cannot preserve unknown alarm recurrence")
        sound = alarm_sound(alarm)
        if not isinstance(sound, str) or not sound:
            raise ServiceValidationError("Cannot preserve the alarm's sound")
        if (
            alarm.get("type") == "MusicAlarm" or alarm.get("musicEntity")
        ) and not alarm.get("musicAlarmId"):
            raise ServiceValidationError("Music alarm has no music asset ID")
        start = None
        if ATTR_DAYS not in call.data and not days:
            start = datetime.date.fromisoformat(original[2])
        # Compute the target after any cooldown, including a midnight rollover.
        await self._verify_alarm(login_obj, serial, alarm)
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        if not account or self._echo_timezone(account, serial) != time_zone:
            raise ServiceValidationError(
                "Echo timezone changed. Refresh the list and retry."
            )
        if start is not None:
            when = next_alarm_time(call.data[ATTR_TIME], [], start, time_zone)
            recurrence = None
        else:
            when, recurrence = resolve_alarm_schedule(
                call.data[ATTR_TIME], days, time_zone
            )
        # AlexaPy's update endpoint activates alarms. Leave time to cancel them.
        loop = asyncio.get_running_loop()
        now = dt_util.now(time_zone)
        target = (
            datetime.datetime.fromisoformat(when)
            .replace(tzinfo=now.tzinfo)
            .astimezone(datetime.UTC)
        )
        remaining = (target - now.astimezone(datetime.UTC)).total_seconds()
        if remaining <= _ALARM_MIN_LEAD_SECONDS:
            raise ServiceValidationError(
                "An edited alarm must be scheduled more than five minutes ahead"
            )
        deadline = loop.time() + remaining
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        if (
            not account
            or safe_get(account, ["notifications", serial, "Alarm", index]) != alarm
        ):
            raise HomeAssistantError("The alarm changed. Refresh the list and retry.")
        key = (serial, index)
        if (
            account is not owner
            or account.get("alarm_writes", {}).get(key) is not operation
            or operation["cancel"]
            or operation.get("missing")
            or operation.get("replaced")
            or operation.get("recheck")
            or operation.get("deleted")
        ):
            raise HomeAssistantError("The alarm changed. Refresh the list and retry.")
        # A concurrent ID-less observation can leave the snapshot unchanged.
        self._require_alarm_identity(account, key, alarm)
        account["alarm_updates"].add(key)
        account.setdefault("unsettled_edits", set()).add(key)
        # A successful cloud read can still contain the pre-edit schedule.
        expected = account.setdefault("expected_alarm_schedules", {})[key] = (
            AlarmExpectation(
                alarm.get("id"),
                original,
                (when[11:19], recurrence, when[:10] if not recurrence else None),
            )
        )
        rejected = False
        try:
            # Leave at least two minutes for cancellation and the retry.
            async with asyncio.timeout_at(deadline - _CANCEL_RESERVE_SECONDS):
                result = await self._change_alarm(
                    AlexaAPI.update_alarm(login_obj, index, when, recurrence, sound),
                    login_obj,
                    serial,
                    entity_id,
                    "update_alarm",
                    alarm_index=alarm["notificationIndex"],
                )
                self._check_alarm_result(operation)
                expected.edit_acknowledged = True
                expected.retry_after = monotonic() + _REVERTED_EDIT_GRACE
                return result
        except (AlarmRefused, asyncio.CancelledError):
            expected.retry_after = monotonic() + _UNCERTAIN_EDIT_GRACE
            raise
        except HomeAssistantError as err:
            # A rate-limit response confirms that the PUT was rejected. Transport
            # failures and task cancellation leave the outcome unknown.
            if isinstance(err.__cause__, AlexapyTooManyRequestsError):
                rejected = True
                account["unsettled_edits"].discard(key)
                account["expected_alarm_schedules"].pop(key, None)
            else:
                expected.retry_after = monotonic() + _UNCERTAIN_EDIT_GRACE
            raise
        except TimeoutError as err:
            expected.retry_after = monotonic() + _UNCERTAIN_EDIT_GRACE
            raise HomeAssistantError(
                "Alarm update timed out. Check the Alexa app."
            ) from err
        finally:
            # Even a timed-out PUT can activate the alarm after a concurrent cancel.
            if operation.get("deleted"):
                raise HomeAssistantError("Alarm deleted during update")
            if not rejected and (disabled or operation["cancel"]):
                await self._finish_alarm_off(
                    login_obj,
                    index,
                    serial,
                    entity_id,
                    deadline,
                    target,
                    account,
                    alarm,
                    operation,
                )

    async def _finish_alarm_off(
        self,
        login_obj,
        index,
        serial,
        entity_id,
        deadline,
        target,
        account,
        alarm,
        operation,
    ):
        """Hold the alarm lock through cleanup, including repeated stops."""
        # The caller can stop while OFF or its retry is in flight.
        restore = asyncio.create_task(
            self._restore_alarm_off(
                login_obj,
                index,
                serial,
                entity_id,
                deadline,
                target,
                account,
                alarm,
                operation,
            )
        )
        try:
            interrupted = False
            while not restore.done():
                try:
                    await asyncio.shield(restore)
                except asyncio.CancelledError:
                    interrupted = True
            restore.result()
            if interrupted:
                raise asyncio.CancelledError
        finally:
            # Schedule on the parent task so the worker runs after unlock.
            refresh = self._functions.get("schedule_notifications_refresh")
            if callable(refresh):
                refresh(
                    self.hass,
                    login_obj.email,
                    device_serial=serial,
                    reason="update_alarm_restore_disabled",
                    alarm_index=index,
                    url=getattr(login_obj, "url", None),
                )

    async def _restore_alarm_off(
        self,
        login,
        index,
        serial,
        entity_id,
        deadline,
        target,
        account,
        alarm,
        operation,
    ):
        """Share the ring deadline across both attempts, even after a late PUT."""
        loop = asyncio.get_running_loop()
        key = (serial, index)

        def check_owner():
            # Shielded cleanup can outlive the account or its write lock.
            current_account = get_account_or_none(
                self.hass, login.email, getattr(login, "url", None)
            )
            if (
                current_account is not account
                or account.get("alarm_writes", {}).get(key) is not operation
            ):
                self.hass.bus.async_fire(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": entity_id, "alarm_id": index},
                )
                raise HomeAssistantError(
                    "Account reloaded during cancellation. The alarm may be enabled. "
                    "Check this alarm in the Alexa app."
                )

        for attempt in range(2):
            check_owner()
            if operation.get("deleted"):
                raise HomeAssistantError("Alarm deleted during cancellation")
            # If the deadline already passed, still make a bounded recovery attempt.
            budget = _CANCEL_ATTEMPT_SECONDS
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining > 0:
                    budget = min(budget, remaining if attempt else remaining / 2)
            current = safe_get(account, ["notifications", serial, "Alarm", index])
            confirmed = False
            recheck = operation.get("recheck", False)
            if (
                (recheck or key in account.get("omitted_alarm_keys", set()))
                and valid_alarm_id(alarm.get("id"))
                and not operation.get("missing")
                and not operation.get("replaced")
                and deadline is not None
                and deadline > loop.time()
            ):
                before = current
                started = loop.time()
                confirmed = await self._confirm_restore_target(
                    login, key, alarm, budget / 2, account
                )
                budget -= loop.time() - started
                check_owner()
                if operation.get("deleted"):
                    raise HomeAssistantError("Alarm deleted during cancellation")
                current = safe_get(account, ["notifications", serial, "Alarm", index])
                confirmed = (
                    confirmed
                    and budget > 0
                    and current is before
                    and key not in account.get("alarm_replacements", {})
                    and (recheck or key in account.get("omitted_alarm_keys", set()))
                )
            uncertain = (
                operation.get("missing")
                or not current
                or (
                    (recheck or key in account.get("unverified_alarm_ids", {}))
                    and not confirmed
                )
            )
            if (
                operation.get("replaced")
                or (current and current.get("id") != alarm.get("id"))
                or uncertain
            ):
                self.hass.bus.async_fire(
                    "alexa_media_alarm_restore_failed",
                    {"entity_id": entity_id, "alarm_id": index},
                )
                raise HomeAssistantError(
                    "Alarm replaced or original ID unconfirmed during cancellation. "
                    "The alarm may be enabled. Check this alarm in the Alexa app."
                )
            if current:
                alarm = current
            # A bounded recheck covers only uncertainty seen before dispatch.
            marker = account.get("unverified_alarm_ids", {}).get(key)
            was_omitted = key in account.get("omitted_alarm_keys", set())
            try:
                async with asyncio.timeout(budget):
                    await self._change_alarm(
                        AlexaAPI.disable_alarm(login, index),
                        login,
                        serial,
                        entity_id,
                        "update_alarm_restore_disabled",
                    )
                break
            except (HomeAssistantError, TimeoutError) as err:
                check_owner()
                if attempt:
                    self.hass.bus.async_fire(
                        "alexa_media_alarm_restore_failed",
                        {"entity_id": entity_id, "alarm_id": index},
                    )
                    raise HomeAssistantError(
                        "The alarm may be enabled because restoring its disabled "
                        "state failed. Check this alarm in the Alexa app."
                    ) from err
                if (
                    deadline is None
                    or deadline - loop.time() > 2 * _CANCEL_RETRY_SECONDS
                ):
                    await asyncio.sleep(_CANCEL_RETRY_SECONDS)
        if operation.get("deleted"):
            raise HomeAssistantError("Alarm deleted during cancellation")
        check_owner()
        # A successful index-based OFF cannot confirm the original alarm
        # after a concurrent read has reported replacement or disappearance.
        if (
            operation.get("replaced")
            or operation.get("missing")
            or operation.get("recheck", False) != recheck
            or (key in account.get("omitted_alarm_keys", set()) and not was_omitted)
            or (
                key in account.get("unverified_alarm_ids", {})
                and account["unverified_alarm_ids"][key] is not marker
            )
        ):
            self.hass.bus.async_fire(
                "alexa_media_alarm_restore_failed",
                {"entity_id": entity_id, "alarm_id": index},
            )
            raise HomeAssistantError(
                "Alarm replaced or unconfirmed during cancellation. The alarm may be enabled. Check the Alexa app."
            )
        expected = account.get("expected_alarm_schedules", {}).get(key)
        if deadline is None and not expected:
            # No schedule changed. Only wait for confirmation of the final OFF.
            expected = AlarmExpectation(
                alarm.get("id"),
                (),
                (),
                activation_version=None,
                compensating_enable=True,
            )
            account.setdefault("expected_alarm_schedules", {})[key] = expected
            account.setdefault("unsettled_edits", set()).add(key)
        self._publish_alarm_off(login, serial, alarm, account)
        if deadline is not None and (
            loop.time() >= deadline
            or dt_util.now(datetime.UTC).astimezone(datetime.UTC) >= target
        ):
            raise HomeAssistantError(
                "Cancellation was confirmed late. The alarm may have rung. Check the Alexa app."
            )

    async def enable_alarm(self, call: ServiceCall) -> bool:
        """Turn an alarm on.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        async with self._alarm_write(call, require_fresh_list=False) as (
            entity_id,
            resolved,
            owner,
            operation,
        ):
            login, serial, alarm, _ = resolved
            account = get_account_or_none(
                self.hass, login.email, getattr(login, "url", None)
            )
            index = alarm["notificationIndex"]
            if account is not owner:
                raise HomeAssistantError("Account changed. Retry shortly.")
            try:
                result = await self._enable_alarm(entity_id, resolved)
            finally:
                if operation.get("deleted"):
                    raise HomeAssistantError("Alarm deleted during enable")
                if operation["cancel"]:
                    await self._finish_alarm_off(
                        login,
                        index,
                        serial,
                        entity_id,
                        None,
                        None,
                        account,
                        alarm,
                        operation,
                    )

            if operation["cancel"]:
                raise HomeAssistantError("Enable was superseded by a cancellation.")
            self._check_alarm_result(operation)
            return result

    async def _enable_alarm(self, entity_id: str, resolved) -> bool:
        """Enable using a settled schedule."""
        login_obj, serial, alarm, time_zone = resolved
        try:
            if not valid_alarm_clock(alarm.get("originalTime")):
                raise ValueError("Invalid local alarm time")
            alarm_time = datetime.time.fromisoformat(alarm["originalTime"]).replace(
                microsecond=0
            )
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
            AlexaAPI.enable_alarm(
                login_obj, alarm["notificationIndex"], when, alarm_sound(alarm)
            ),
            login_obj,
            serial,
            entity_id,
            SERVICE_ENABLE_ALARM,
            alarm_index=alarm["notificationIndex"],
        )

    @staticmethod
    def _check_alarm_result(operation):
        """An index-addressed acknowledgement cannot confirm a replaced alarm."""
        if operation.get("deleted"):
            raise HomeAssistantError(
                "Alarm deleted during the request. Check the Alexa app."
            )
        if operation.get("replaced") or operation.get("missing"):
            raise HomeAssistantError(
                "Alarm replaced or missing during the request. Check the alarm in the Alexa app."
            )

    async def disable_alarm(self, call: ServiceCall) -> bool:
        """Turn an alarm off without deleting it.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        async with self._alarm_write(call, needs_schedule=False) as (
            entity_id,
            resolved,
            original_account,
            operation,
        ):
            login_obj, serial, alarm, _ = resolved
            await self._change_alarm(
                AlexaAPI.disable_alarm(login_obj, alarm["notificationIndex"]),
                login_obj,
                serial,
                entity_id,
                SERVICE_DISABLE_ALARM,
                alarm_index=alarm["notificationIndex"],
            )
            self._check_alarm_result(operation)
            self._publish_alarm_off(login_obj, serial, alarm, original_account)
            return True

    def _publish_alarm_off(self, login_obj, serial, alarm, original_account):
        """Notify only the matching alarm in the original runtime."""
        # Cancel the sensor callback without waiting for AlexaPy's read cooldown.
        account = get_account_or_none(
            self.hass, login_obj.email, getattr(login_obj, "url", None)
        )
        alarms = safe_get(account, ["notifications", serial, "Alarm"], {})
        index = alarm["notificationIndex"]
        current = alarms.get(index)
        if account is original_account and account:
            expected = account.get("expected_alarm_schedules", {}).get((serial, index))
            if expected and expected.alarm_id == alarm.get("id"):
                expected.restored_at = monotonic()
                expected.observed_on = 0
        if (
            account is original_account
            and current
            and (
                current is alarm
                or (
                    alarm.get("id")
                    and current.get("id") == alarm["id"]
                    and alarm.get("version") is not None
                    and current.get("version") == alarm["version"]
                    and current.get("status") == alarm.get("status")
                )
            )
        ):
            if current.get("status") in ("ON", "SNOOZED"):
                account.setdefault("alarm_before_disable", {})[
                    (serial, index)
                ] = current
            snapshot = account["notifications"]
            account["notifications"] = {
                **snapshot,
                serial: {
                    **snapshot[serial],
                    "Alarm": {**alarms, index: {**current, "status": "OFF"}},
                },
            }
            async_dispatcher_send(
                self.hass,
                f"{DOMAIN}_{hide_email(login_obj.email)}"[:32],
                {
                    "alarm_changed": (serial, index),
                    "notification_update": {
                        "dopplerId": {"deviceSerialNumber": serial}
                    },
                },
            )

    async def skip_next_alarm(self, call: ServiceCall) -> bool:
        """Request skipping the next occurrence of an active recurring alarm."""
        async with self._alarm_write(call, require_fresh_list=False) as (
            entity_id,
            resolved,
            _,
            operation,
        ):
            login_obj, serial, alarm, _ = resolved
            index = alarm["notificationIndex"]
            if alarm.get("status") != "ON" or not alarm_days(alarm):
                raise ServiceValidationError(
                    f"Only active recurring alarms can be skipped on {entity_id}"
                )
            result = await self._change_alarm(
                AlexaAPI.skip_next_alarm(login_obj, index),
                login_obj,
                serial,
                entity_id,
                SERVICE_SKIP_NEXT_ALARM,
                alarm_index=index,
            )
            self._check_alarm_result(operation)
            return result

    async def delete_alarm(self, call: ServiceCall) -> bool:
        """Delete an alarm.

        Arguments:
            call.ATTR_ENTITY_ID {str} -- Alexa Media Player entity.
            call.ATTR_ALARM_ID {str} -- Alarm id or notificationIndex.

        """
        async with self._alarm_write(call, needs_schedule=False, deleting=True) as (
            entity_id,
            resolved,
            account,
            operation,
        ):
            login_obj, serial, alarm, _ = resolved
            # Exclude computed dates and converted snooze timestamps.
            notification = {
                k: v
                for k, v in alarm.items()
                if k != "date_time" and not isinstance(v, datetime.datetime)
            }
            result = await self._change_alarm(
                AlexaAPI.delete_notification(login_obj, notification),
                login_obj,
                serial,
                entity_id,
                SERVICE_DELETE_ALARM,
                alarm_index=alarm["notificationIndex"],
            )
            operation["deleted"] = True
            operation["deleted_id"] = alarm.get("id")
            # Bound deleted identities to this runtime, independent of index reuse.
            if isinstance(alarm.get("id"), (str, int)):
                deleted = account.setdefault("deleted_alarms", {})
                deleted[(serial, alarm["id"])] = None
                if len(deleted) > 128:
                    deleted.pop(next(iter(deleted)))
            return result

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

        async def _collect_history_for_account(login_obj) -> None:
            """Collect history entries for a single account matching the target device."""
            # Get the history records. Input: time_from, time_to (both None here).
            history_data = await AlexaAPI.get_customer_history_records(
                login_obj, None, None
            )
            if not history_data:
                return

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

        # Iterate accounts and collect history
        for account_key, account_dict in self._get_accounts().items():
            email = getattr(account_dict, "email", "")
            login_obj = account_dict["login_obj"]
            try:
                await _collect_history_for_account(login_obj)
            except AlexapyConnectionError:
                _LOGGER.exception(
                    "Error retrieving history for %s",
                    hide_email(email),
                )
            except AlexapyLoginError:
                _LOGGER.exception(
                    "Login error retrieving history for %s",
                    hide_email(email),
                )
                report_relogin_required(self.hass, login_obj, email)

            except asyncio.CancelledError:
                # Let HA cancellation propagate
                raise
            except Exception:
                # Fallback for truly unexpected errors
                _LOGGER.exception(
                    "Unexpected error retrieving history for %s",
                    hide_email(email),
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
        return email, matches[0]["login_obj"]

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
