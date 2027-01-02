"""Edge-case tests for module helpers and setup closures in __init__.py."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from alexapy import AlexapyConnectionError, AlexapyLoginError
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_URL
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.util import dt as dt_util, slugify
import integration_test_helpers
from integration_test_helpers import (
    ECHO,
    EMAIL,
    _FakeHTTP2,
    _make_login,
    _StopSetup,
    _timed_out,
    capture_setup,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockEntityPlatform,
    async_capture_events,
    async_fire_time_changed,
)
from runtime_test_helpers import install_account

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import CONF_DEBUG, DATA_ALEXAMEDIA, DOMAIN
from custom_components.alexa_media.runtime_data import AlexaRuntimeData
from custom_components.alexa_media.sensor import AlarmSensor, TimerSensor

OTHER_SERIAL = "G090EDGE00000002"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


@pytest.fixture(autouse=True)
def _reset_fake_state():
    """Keep class-level fake state from leaking between tests."""
    _FakeHTTP2.last = None
    _FakeHTTP2.run_error = None
    _FakeLogin.instances = []
    _FakeLogin.login_error = None
    yield
    _FakeHTTP2.last = None
    _FakeHTTP2.run_error = None
    _FakeLogin.instances = []
    _FakeLogin.login_error = None


def _closure_value(func, name):
    """Return one free variable captured by a nested closure."""
    index = func.__code__.co_freevars.index(name)
    return func.__closure__[index].cell_contents


def _captured_update_last_called(account):
    trigger = account["last_called_probe_trigger"]
    worker = _closure_value(trigger, "_last_called_probe_worker")
    return _closure_value(worker, "update_last_called")


def test_queue_activity_ignores_empty_serial_and_bad_timestamp():
    account: dict = {}
    alexa_media._queue_last_called_activity(
        account,
        device_serial="",
        customer_id="CUSTOMER",
        activity_ts=10,
        command="PUSH",
    )
    assert "last_called_activity_queue" not in account

    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id="CUSTOMER",
        activity_ts="not-a-number",
        command="PUSH",
    )
    assert account["last_called_activity_queue"] == [
        {
            "serial": ECHO,
            "customer_id": "CUSTOMER",
            "activity_ts": 0,
            "latest_activity_ts": 0,
            "pushes": 1,
            "command": "PUSH",
        }
    ]

    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id="CUSTOMER",
        activity_ts=200,
        command="PUSH_VOLUME_CHANGE",
    )
    item = account["last_called_activity_queue"][0]
    assert item["activity_ts"] == 200
    assert item["latest_activity_ts"] == 200
    assert item["pushes"] == 2
    assert item["command"] == "PUSH_VOLUME_CHANGE"

    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id="CUSTOMER",
        activity_ts=100,
        command="PUSH",
    )
    item = account["last_called_activity_queue"][0]
    assert item["activity_ts"] == 100
    assert item["latest_activity_ts"] == 200
    assert item["pushes"] == 3

    alexa_media._queue_last_called_activity(
        account,
        device_serial=ECHO,
        customer_id="CUSTOMER",
        activity_ts=None,
        command="PUSH",
    )
    item = account["last_called_activity_queue"][0]
    assert item["activity_ts"] == 100
    assert item["latest_activity_ts"] == 0
    assert item["pushes"] == 4


def test_push_healthy_variants(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(alexa_media.time, "time", lambda: now)

    assert alexa_media._push_healthy({}) is False
    assert alexa_media._push_healthy({"http2": None}) is False

    http2 = MagicMock()
    http2.client.is_closed = False
    http2.last_activity = None
    account = {"http2": http2}
    assert alexa_media._push_healthy(account) is True

    account["http2error"] = alexa_media.HTTP2_ERROR_THRESHOLD
    assert alexa_media._push_healthy(account) is False
    account["http2error"] = 0

    account["last_push_activity"] = now - alexa_media.LAST_PUSH_INACTIVITY_SECONDS - 1
    assert alexa_media._push_healthy(account) is False
    account["last_push_activity"] = now - 1
    assert alexa_media._push_healthy(account) is True

    # A keepalive alone cannot supersede the last command's age.
    http2.last_activity = dt_util.utc_from_timestamp(now)
    account["last_push_activity"] = now - alexa_media.LAST_PUSH_INACTIVITY_SECONDS - 1
    assert alexa_media._push_healthy(account) is False

    # A stalled stream also needs polling before the first command arrives.
    account["last_push_activity"] = 0
    http2.last_activity = dt_util.utc_from_timestamp(
        now - alexa_media.LAST_PUSH_INACTIVITY_SECONDS - 1
    )
    assert alexa_media._push_healthy(account) is False
    http2.last_activity = dt_util.utc_from_timestamp(now)
    assert alexa_media._push_healthy(account) is True


@pytest.mark.asyncio
async def test_remove_stale_echo_entities_retires_all_dependent_state():
    """Pruning an Echo removes its dependent entities and runtime bookkeeping."""
    removed = []

    def _entity(serial=None, via_serial=False, with_hass=True):
        entity = MagicMock()
        entity.hass = MagicMock() if with_hass else None
        entity.async_remove = AsyncMock(side_effect=lambda: removed.append(entity))
        if serial is not None:
            if via_serial:
                entity._serial = serial
                entity._client = None
            else:
                entity._client = SimpleNamespace(device_serial_number=serial)
        return entity

    sensor = _entity()
    nested_sensor = _entity()
    switch = _entity()
    number = _entity()
    display_number = _entity()
    button = _entity()
    kids_switch = _entity(ECHO)
    other_kids_switch = _entity("OTHER")
    select = _entity(ECHO)
    connectivity = _entity(ECHO, via_serial=True)
    other_contact = MagicMock()
    kids_switch_list = [kids_switch, other_kids_switch]
    select_list = [select]
    binary_list = [connectivity, other_contact]
    display_state = MagicMock()
    cancelled_probe = MagicMock()
    cancelled_probe.done.return_value = False
    finished_probe = MagicMock()
    finished_probe.done.return_value = True
    kids_state = MagicMock()
    pending = {ECHO, "OTHER"}
    retire_alarm_switches = AsyncMock()
    notifications = {
        "process_timestamp": object(),
        ECHO: {"Alarm": {"idx": {}}},
        "OTHER": {"Alarm": {}},
    }
    connectivity_state = SimpleNamespace(discard=MagicMock())
    account = {
        "notifications": notifications,
        "echo_connectivity": connectivity_state,
        "last_volumes": {ECHO: {"volume": 1}, "OTHER": {"volume": 2}},
        "last_equalizer": {ECHO: {"bands": []}, "OTHER": {"bands": [1]}},
        "alarms_restored": {(ECHO, "idx"): 1.0, ("OTHER", "idx"): 1.0},
        "reported_dismissals": {(ECHO, "idx", 1), ("OTHER", "idx", 1)},
        "retire_alarm_switches": retire_alarm_switches,
        "entities": {
            "sensor": {ECHO: {"Alarm": sensor, "Nested": {"Timer": nested_sensor}}},
            "switch": {ECHO: {"shuffle": switch}},
            "number": {
                ECHO: number,
                f"{ECHO}_display_brightness": display_number,
            },
            "button": {
                ECHO: button,
                "routine": _entity(ECHO),
                "other": MagicMock(),
            },
            "amazon_kids_switch": kids_switch_list,
            "select": select_list,
            "binary_sensor": binary_list,
        },
        "devices": {
            "switch": {ECHO: {"dnd": True}, "OTHER": {"dnd": True}},
            "number": {ECHO: {"notification_volume": True}, "OTHER": {}},
        },
        "amazon_kids": kids_state,
        "display_states": {ECHO: display_state, "OTHER": MagicMock()},
        "display_probes": {ECHO: cancelled_probe, "OTHER": finished_probe},
        "display_unsupported": {ECHO},
        "display_probe_failed": {ECHO},
        "display_probe_pending": pending,
    }

    await alexa_media._async_remove_stale_echo_entities(
        MagicMock(async_add_executor_job=AsyncMock()), account, ECHO
    )

    assert account["entities"]["sensor"] == {}
    assert account["entities"]["switch"] == {}
    assert account["entities"]["number"] == {}
    assert ECHO not in account["entities"]["button"]
    assert "routine" not in account["entities"]["button"]
    assert "other" in account["entities"]["button"]
    assert kids_switch_list == [other_kids_switch]
    assert select_list == []
    assert binary_list == [other_contact]
    for entity in (
        sensor,
        nested_sensor,
        switch,
        number,
        display_number,
        button,
        kids_switch,
        select,
        connectivity,
    ):
        entity.async_remove.assert_awaited_once()
    other_kids_switch.async_remove.assert_not_awaited()
    assert account["devices"]["switch"] == {"OTHER": {"dnd": True}}
    assert account["devices"]["number"] == {"OTHER": {}}
    kids_state.untrack.assert_called_once_with(ECHO)
    display_state.async_stop.assert_called_once()
    cancelled_probe.cancel.assert_called_once()
    finished_probe.cancel.assert_not_called()
    assert account["display_unsupported"] == set()
    assert account["display_probe_failed"] == set()
    assert pending == {"OTHER"}
    retire_alarm_switches.assert_awaited_once_with(ECHO)
    assert ECHO not in notifications
    assert "OTHER" in notifications
    connectivity_state.discard.assert_called_once_with(ECHO)
    assert ECHO not in account["last_volumes"]
    assert ECHO not in account["last_equalizer"]
    assert all(ECHO not in key for key in account["alarms_restored"])
    assert all(ECHO not in key for key in account["reported_dismissals"])


@pytest.mark.asyncio
async def test_remove_stale_echo_entities_handles_unadded_and_missing_maps():
    """Removal skips entities never added and tolerates partial runtime data."""
    unadded = MagicMock(hass=None)
    unadded._client = SimpleNamespace(device_serial_number=ECHO)
    account = {
        "entities": {
            "sensor": None,
            "switch": None,
            "number": None,
            "button": None,
            "amazon_kids_switch": None,
            "select": "invalid",
            "binary_sensor": [unadded],
        },
        "devices": None,
    }
    await alexa_media._async_remove_stale_echo_entities(
        MagicMock(async_add_executor_job=AsyncMock()), account, ECHO
    )
    assert account["entities"]["binary_sensor"] == []
    unadded.async_remove.assert_not_called()
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock()
    await alexa_media._async_remove_stale_echo_entities(hass, {"entities": None}, ECHO)
    await alexa_media._async_remove_stale_echo_entities(
        hass,
        {
            "entities": {
                "sensor": {ECHO: None},
                "switch": {ECHO: None},
                "number": {ECHO: None},
            },
            "devices": {"switch": None, "number": None},
        },
        ECHO,
    )
    await alexa_media._async_remove_stale_echo_entities(
        hass, {"entities": {}, "amazon_kids": SimpleNamespace()}, ECHO
    )


@pytest.mark.asyncio
async def test_remove_stale_echo_entities_cancels_idle_display_reload():
    """Clearing the last pending display probe cancels the scheduled reload."""
    unsub = MagicMock()
    hass = MagicMock()
    account = {
        "entities": {},
        "display_probe_pending": {ECHO},
        "display_reload_unsub": unsub,
    }
    await alexa_media._async_remove_stale_echo_entities(hass, account, ECHO)
    unsub.assert_called_once_with()
    assert "display_reload_unsub" not in account


def test_entity_backed_device_identifiers_cache_and_defensive_checks():
    class BrokenInfo:
        @property
        def identifiers(self):
            raise RuntimeError("boom")

    good_info = SimpleNamespace(
        identifiers={
            (DOMAIN, "GOOD1"),
            (DOMAIN, "X", "extra"),
            "not-a-tuple",
        }
    )
    dict_info = {"identifiers": [(DOMAIN, "GOOD2"), (DOMAIN,)]}
    entity = SimpleNamespace(device_info=good_info)
    dict_entity = SimpleNamespace(device_info=dict_info)
    broken = SimpleNamespace(device_info=BrokenInfo())

    account = {
        "entities": {
            "media_player": {ECHO: entity},
            "sensor": None,
            "light": [dict_entity, broken, None],
            "binary_sensor": (entity,),
            "switch": {("tuple", "key")},
        }
    }

    assert alexa_media._entity_backed_device_identifiers(account) == {
        "GOOD1",
        "GOOD2",
    }
    assert alexa_media._entity_backed_device_identifiers({}) == set()
    assert alexa_media._entity_backed_serials({"entities": None}) == set()
    assert alexa_media._entity_backed_serials(
        {
            "entities": {
                "sensor": {
                    "AQM": {"Air_Quality": object()},
                    "EMPTY": {},
                    "BAD": None,
                    "": {"Air_Quality": object()},
                    1: {"Air_Quality": object()},
                }
            }
        }
    ) == {"AQM"}


def test_live_device_identifiers_collects_inventory_and_entities():
    """Live identifiers cover account, media players, entities, and inventory."""
    entry = SimpleNamespace(entry_id="entry", data={"email": EMAIL})
    entity = SimpleNamespace(
        device_info=SimpleNamespace(identifiers={(DOMAIN, "ENTITY-ID")})
    )
    stale_entity = SimpleNamespace(
        unique_id="STALE-ENTITY",
        device_info=SimpleNamespace(identifiers={(DOMAIN, "STALE-ENTITY")}),
    )
    account = {
        "entities": {
            "media_player": {
                "ENTITY": entity,
                "STALE": stale_entity,
                ECHO: SimpleNamespace(unique_id=ECHO),
                1: SimpleNamespace(unique_id="IGNORED"),
            }
        },
        "devices": {
            "media_player": {ECHO: {}},
            "light": [
                {"id": "light-id", "device_serial": "light-serial"},
                {"id": 1},
                "bad",
            ],
            "binary_sensor": [{"id": "contact-id"}],
            "smart_switch": [{"device_serial": "plug-serial"}],
            "temperature": [{"id": "temp-id"}],
            "air_quality": [{"id": "aq-id"}],
            "aiaqm": [{"id": "aqm-id", "device_serial": "aqm-serial"}],
            "guard": [{"id": "guard-id"}],
        },
    }
    expected = {
        "account_entry",
        "ENTITY-ID",
        ECHO,
        slugify(f"{ECHO}_{EMAIL}"),
        "light-id",
        "light-serial",
        "contact-id",
        "plug-serial",
        "temp-id",
        "aq-id",
        "aqm-id",
        "aqm-serial",
        "guard-id",
    }
    assert alexa_media._live_device_identifiers(account, entry, EMAIL) == expected
    # Without email, the slug is omitted but serial identifiers remain.
    account_no_email = {
        "devices": {"media_player": {ECHO: {}, "": {}, 1: {}}},
    }
    assert alexa_media._live_device_identifiers(account_no_email, entry, None) == {
        "account_entry",
        ECHO,
    }
    assert alexa_media._live_device_identifiers(
        {"devices": "invalid"}, entry, EMAIL
    ) == {
        "account_entry",
    }
    assert alexa_media._live_device_identifiers(
        {"devices": {"media_player": "invalid", "light": None, "binary_sensor": "bad"}},
        entry,
        EMAIL,
    ) == {"account_entry"}


def test_live_device_identifiers_uses_home_assistant_slug():
    """Media player slug identifiers match the legacy slugify form."""
    entry = SimpleNamespace(entry_id="entry", data={"email": EMAIL})
    account = {"devices": {"media_player": {"SERIAL-1": {}}}}
    assert f"serial_1_{EMAIL}".replace("@", "_").replace(
        ".", "_"
    ) in alexa_media._live_device_identifiers(account, entry, EMAIL)
    assert slugify(f"SERIAL-1_{EMAIL}") in alexa_media._live_device_identifiers(
        account, entry, EMAIL
    )


@pytest.mark.asyncio
async def test_remove_config_entry_device_only_for_stale_devices():
    """Manual device deletion is refused for devices still in the account."""
    entry = SimpleNamespace(
        entry_id="entry",
        data={"email": EMAIL},
        runtime_data={
            "entities": {},
            "should_get_network": False,
            "devices": {
                "media_player": {ECHO: {}},
                "light": [{"id": "light-id"}],
            },
        },
    )
    hass = MagicMock()
    live = SimpleNamespace(identifiers={(DOMAIN, ECHO)})
    inventory = SimpleNamespace(identifiers={(DOMAIN, "light-id")})
    account = SimpleNamespace(identifiers={(DOMAIN, "account_entry")})
    stale = SimpleNamespace(identifiers={(DOMAIN, "STALE")})
    foreign = SimpleNamespace(identifiers={("other", "light-id")})

    assert not await alexa_media.async_remove_config_entry_device(hass, entry, live)
    assert not await alexa_media.async_remove_config_entry_device(
        hass, entry, inventory
    )
    assert not await alexa_media.async_remove_config_entry_device(hass, entry, account)
    assert await alexa_media.async_remove_config_entry_device(hass, entry, foreign)
    assert await alexa_media.async_remove_config_entry_device(hass, entry, stale)

    entry.runtime_data["should_get_network"] = True
    assert not await alexa_media.async_remove_config_entry_device(hass, entry, stale)
    entry.runtime_data["should_get_network"] = False
    entry.runtime_data["devices"] = None
    assert not await alexa_media.async_remove_config_entry_device(hass, entry, stale)
    entry.runtime_data = None
    assert not await alexa_media.async_remove_config_entry_device(hass, entry, live)


def test_state_entity_ids_handles_single_sensor_and_alarm_panel():
    temp = MagicMock(enabled=True, alexa_entity_id="sensor.temp")
    disabled = MagicMock(enabled=False, alexa_entity_id="sensor.disabled")
    single_air = MagicMock(enabled=True, alexa_entity_id="sensor.air")
    guard = MagicMock(enabled=True, unique_id="guard-1")
    entities = {
        "sensor": {
            "S1": "legacy-invalid",
            "S2": {
                "Temperature": temp,
                "Battery": disabled,
                "Air_Quality": single_air,
            },
        },
        "light": [],
        "binary_sensor": [],
        "smart_switch": [],
        "alarm_control_panel": {"S1": guard},
    }

    registered, enabled = alexa_media._state_entity_ids(entities)

    assert registered == {
        "sensor.temp",
        "sensor.disabled",
        "sensor.air",
        "guard-1",
    }
    assert enabled == {"sensor.temp", "sensor.air", "guard-1"}


def test_select_payload_filters_invalid_and_stale_records():
    queue = [
        {
            "serial": ECHO,
            "customer_id": "CUSTOMER",
            "activity_ts": 200_000,
            "latest_activity_ts": 200_000,
        }
    ]
    records = [
        # Invalid timestamp sorts last, then is rejected on the second parse.
        {
            "deviceSerialNumber": ECHO,
            "creationTimestamp": "bad",
            "description": {"summary": "bad timestamp"},
        },
        # Missing serial.
        {"description": {"summary": "no serial"}, "creationTimestamp": 300_000},
        # Unknown serial.
        {
            "deviceSerialNumber": OTHER_SERIAL,
            "creationTimestamp": 300_000,
            "description": {"summary": "other device"},
        },
        # Invalid utterance type.
        {
            "deviceSerialNumber": ECHO,
            "creationTimestamp": 300_000,
            "utteranceType": "WAKE_WORD_ONLY",
            "description": {"summary": "wake word"},
        },
        # Invalid summary.
        {
            "deviceSerialNumber": ECHO,
            "creationTimestamp": 300_000,
            "description": {"summary": "!!!"},
        },
        # At or below the watermark.
        {
            "deviceSerialNumber": ECHO,
            "creationTimestamp": 50_000,
            "description": {"summary": "too old"},
        },
        # Newer than the watermark but older than the queued hint fudge window.
        {
            "deviceSerialNumber": ECHO,
            "creationTimestamp": 100_000,
            "description": {"summary": "stale hint"},
        },
    ]
    account = {
        "last_called_customer_history_ts": 50_000,
        "last_called_last_pushed_activity": {},
    }

    payload, resolved = alexa_media._select_last_called_payload_from_records(
        records, queue, account, {ECHO}
    )
    assert payload is None
    assert resolved == set()

    fresh = {
        "deviceSerialNumber": ECHO,
        "creationTimestamp": 250_000,
        "description": {"summary": "  turn on the lights  "},
        "alexaResponse": "  okay  ",
    }
    payload, resolved = alexa_media._select_last_called_payload_from_records(
        [fresh], queue, account, {ECHO}
    )
    assert payload == {
        "serialNumber": ECHO,
        "timestamp": 250_000,
        "summary": "turn on the lights",
        "response": "okay",
    }
    assert resolved == {(ECHO, "CUSTOMER")}
    assert alexa_media._select_last_called_payload_from_records(
        [], queue, account, {ECHO}
    ) == (None, set())


def test_superseded_keys_ignore_invalid_activity_timestamps():
    record = {
        "deviceSerialNumber": ECHO,
        "creationTimestamp": 1_000_000,
        "description": {"summary": "hello"},
    }
    queue = [{"serial": ECHO, "latest_activity_ts": "invalid"}]
    assert (
        alexa_media._superseded_last_called_activity_keys([record], queue, {ECHO})
        == set()
    )


def test_store_and_dispatch_converts_seconds_and_invalid_timestamp():
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"last_called": None})
    with patch.object(alexa_media, "async_dispatcher_send") as dispatch:
        alexa_media._store_and_dispatch_last_called(
            hass,
            EMAIL,
            {"serialNumber": ECHO, "timestamp": 1_780_000_001, "summary": "hi"},
            account=account,
        )

    assert account["last_called"]["timestamp"] == 1_780_000_001_000
    assert account["last_called_customer_history_ts"] == 1_780_000_001_000
    dispatch.assert_called_once()
    args = dispatch.call_args.args
    assert args[1] == f"{DOMAIN}_{alexa_media.hide_email(EMAIL)}"[0:32]
    assert args[2] == {"last_called_change": account["last_called"]}

    # Invalid/non-numeric timestamps are left untouched and do not advance state.
    with patch.object(alexa_media, "async_dispatcher_send") as dispatch:
        alexa_media._store_and_dispatch_last_called(
            hass,
            EMAIL,
            {"serialNumber": ECHO, "timestamp": "oops", "summary": "new"},
            force=True,
            account=account,
        )
    assert account["last_called"]["timestamp"] == "oops"
    assert account["last_called_customer_history_ts"] == 1_780_000_001_000
    dispatch.assert_called_once()


def test_store_and_dispatch_skips_without_account():
    hass = MagicMock()
    with patch.object(alexa_media, "async_dispatcher_send") as dispatch:
        alexa_media._store_and_dispatch_last_called(
            hass, "missing@example.com", {"summary": "hi"}
        )
    dispatch.assert_not_called()


def test_cooldown_helpers_handle_missing_account():
    assert alexa_media._in_last_called_429_cooldown(None) is False
    assert alexa_media._in_last_called_429_cooldown({}) is False


@pytest.mark.asyncio
async def test_global_last_called_update_failure_paths():
    hass = MagicMock()
    login = _make_login()
    account = install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "last_called_api_lock": asyncio.Lock(),
            "last_called_probe_trigger": MagicMock(),
        },
    )

    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        # Network not allowed returns before any API call.
        login.close_requested = True
        await alexa_media._async_update_last_called_global(hass, login, EMAIL)
        login.close_requested = False
        history.assert_not_awaited()

        # Direct update with a replaced/mismatched login is ignored.
        other_login = _make_login()
        await alexa_media._async_update_last_called_global(
            hass, other_login, EMAIL, direct=True
        )
        history.assert_not_awaited()

    # Success clears a previous 429 backoff.
    account["last_called_probe_backoff_s"] = 30.0
    account["last_called_probe_next_allowed"] = 0.0
    valid = {
        "serialNumber": ECHO,
        "timestamp": 1_780_000_000_000,
        "summary": "hello",
    }
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=valid),
        ),
        patch.object(alexa_media, "async_dispatcher_send"),
    ):
        await alexa_media._async_update_last_called_global(
            hass, login, EMAIL, direct=True
        )
    assert account["last_called_probe_backoff_s"] == 0.0
    assert account["last_called_probe_next_allowed"] == 0.0
    assert account["last_called"] == valid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "expected"),
    [
        (AlexapyConnectionError("down"), None),
        (AlexapyLoginError("login"), None),
        (TypeError("bad header"), None),
        (None, None),
        ("not-a-dict", None),
        ({"serialNumber": ECHO, "summary": "!!!"}, None),
    ],
)
async def test_global_last_called_update_handles_bad_results(effect, expected):
    hass = MagicMock()
    login = _make_login()
    account = install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "last_called_api_lock": asyncio.Lock(),
            "last_called_probe_trigger": MagicMock(),
        },
    )
    if isinstance(effect, BaseException):
        history = AsyncMock(side_effect=effect)
    else:
        history = AsyncMock(return_value=effect)
    with (
        patch.object(alexa_media.AlexaAPI, "get_last_device_serial", history),
        patch.object(alexa_media, "report_relogin_required") as report,
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(
            hass, login, EMAIL, direct=True
        )

    assert account.get("last_called") is None
    dispatch.assert_not_called()
    if isinstance(effect, AlexapyLoginError):
        report.assert_called_once_with(hass, login, EMAIL)
    else:
        report.assert_not_called()


@pytest.mark.asyncio
async def test_global_last_called_update_propagates_cancellation():
    hass = MagicMock()
    login = _make_login()
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "last_called_api_lock": asyncio.Lock(),
            "last_called_probe_trigger": MagicMock(),
        },
    )
    with patch.object(
        alexa_media.AlexaAPI,
        "get_last_device_serial",
        AsyncMock(side_effect=asyncio.CancelledError),
    ):
        with pytest.raises(asyncio.CancelledError):
            await alexa_media._async_update_last_called_global(
                hass, login, EMAIL, direct=True
            )


@pytest.mark.asyncio
async def test_async_setup_rejects_deprecated_yaml_config():
    hass = MagicMock()
    hass.data = {}
    metrics = MagicMock()
    services = MagicMock()
    services.register = AsyncMock()
    config = {DOMAIN: {"accounts": []}}

    with (
        patch.object(alexa_media, "AlexaMetrics", return_value=metrics),
        patch.object(alexa_media, "AlexaMediaServices", return_value=services),
        patch.object(
            alexa_media,
            "async_get_integration",
            AsyncMock(return_value=MagicMock(name="Alexa", version="1.0")),
        ),
        patch.object(alexa_media, "async_create_issue") as issue,
    ):
        assert await alexa_media.async_setup(hass, config) is False

    issue.assert_called_once()
    assert issue.call_args.args[2] == "deprecated_yaml_configuration"
    assert issue.call_args.kwargs["severity"] == alexa_media.IssueSeverity.ERROR


class _FakeLogin:
    """Minimal AlexaLogin replacement for setup_entry edge tests."""

    instances: list[_FakeLogin] = []
    login_error: BaseException | None = None

    def __init__(self, url, email, **kwargs):
        self.url = url
        self.email = email
        self.status = {}
        self.stats = {"login_timestamp": datetime(1, 1, 1), "api_calls": 0}
        self.session = MagicMock(closed=False)
        self.close = AsyncMock()
        self.save_cookiefile = AsyncMock()
        self.load_cookie = AsyncMock(return_value=None)
        self.reset = AsyncMock()
        type(self).instances.append(self)

    async def login(self, cookies=None):
        if type(self).login_error is not None:
            raise type(self).login_error
        self.status["login_successful"] = True


def _entry(email: str = EMAIL):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: email,
            "password": "secret",  # noqa: S105  # nosec B105
            CONF_URL: "amazon.com",
        },
    )


@pytest.mark.asyncio
async def test_setup_entry_session_closed_requires_reauth(hass):
    _FakeLogin.instances = []
    _FakeLogin.login_error = RuntimeError("Session is closed")
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch.object(alexa_media, "AlexaLogin", _FakeLogin),
        patch.object(
            alexa_media,
            "calculate_uuid",
            AsyncMock(return_value={"uuid": "u", "index": 0}),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await alexa_media.async_setup_entry(hass, entry)


@pytest.mark.asyncio
async def test_setup_entry_runtime_error_is_reraised(hass):
    _FakeLogin.instances = []
    _FakeLogin.login_error = RuntimeError("unexpected login failure")
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch.object(alexa_media, "AlexaLogin", _FakeLogin),
        patch.object(
            alexa_media,
            "calculate_uuid",
            AsyncMock(return_value={"uuid": "u", "index": 0}),
        ),
        pytest.raises(RuntimeError, match="unexpected login failure"),
    ):
        await alexa_media.async_setup_entry(hass, entry)
    assert entry.runtime_data["login_in_progress"] is False


@pytest.mark.asyncio
async def test_setup_entry_cancellation_releases_login_ownership(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch.object(
            alexa_media,
            "calculate_uuid",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await alexa_media.async_setup_entry(hass, entry)
    assert entry.runtime_data["login_in_progress"] is False


@pytest.mark.asyncio
async def test_clear_relogin_state_falls_back_to_hass_lookup(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    runtime = AlexaRuntimeData(config_entry=entry)
    entry.runtime_data = runtime
    captured = {}
    account = MagicMock()
    unsub = MagicMock()
    account.pop.side_effect = lambda key, default=None: (
        (unsub,) if key == "relogin_unsubs" else default
    )

    def _capture(_entry, callback):
        captured["callback"] = callback
        return MagicMock()

    with (
        patch.object(
            alexa_media, "_async_on_state_change_if_supported", side_effect=_capture
        ),
        patch.object(alexa_media, "get_account_or_none", return_value=account),
        patch.object(alexa_media, "_stop_display_recovery"),
        patch.object(alexa_media.asyncio, "sleep", AsyncMock()),
        pytest.raises(ConfigEntryNotReady),
    ):
        runtime["login_in_progress"] = True
        await alexa_media.async_setup_entry(hass, entry)

    entry.runtime_data = None
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    with patch.object(alexa_media, "get_account_or_none", return_value=account):
        captured["callback"]()
    unsub.assert_called_once()
    account.pop.assert_any_call("relogin_pending", None)


@pytest.mark.asyncio
async def test_setup_entry_deferred_relogin_without_handler_stays_pending(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    runtime = AlexaRuntimeData(config_entry=entry)
    runtime["relogin_unsubs"] = ()
    runtime["relogin_pending"] = True
    entry.runtime_data = runtime

    async def _fail_uuid(*_args, **_kwargs):
        raise RuntimeError("uuid failure")

    scheduled = []

    def _capture(callback, *args):
        scheduled.append((callback, args))
        return MagicMock()

    with (
        patch.object(alexa_media, "calculate_uuid", side_effect=_fail_uuid),
        patch.object(alexa_media, "AlexaLogin", _FakeLogin),
        patch.object(hass.loop, "call_soon", side_effect=_capture),
        pytest.raises(RuntimeError, match="uuid failure"),
    ):
        await alexa_media.async_setup_entry(hass, entry)
    assert scheduled
    for callback, args in scheduled:
        callback(*args)
    assert runtime["relogin_pending"] is True


@pytest.mark.asyncio
async def test_deferred_dnd_update_exit_paths():
    hass = MagicMock()
    account = install_account(hass, EMAIL, {"login_obj": MagicMock()})
    lock = asyncio.Lock()
    refresh = AsyncMock()

    # Pending already cleared: clean up task entry and return.
    tasks = {EMAIL: object()}
    await alexa_media._run_deferred_dnd_update(
        hass,
        account,
        EMAIL,
        account["login_obj"],
        lock=lock,
        pending={EMAIL: False},
        last_run_times={},
        tasks=tasks,
        refresh=refresh,
    )
    assert tasks == {}
    refresh.assert_not_awaited()

    # Pending cleared while sleeping: return without refreshing.
    pending = {EMAIL: True}
    last_run_times = {EMAIL: datetime.utcnow()}

    async def _clear_pending(_delay):
        pending[EMAIL] = False

    await alexa_media._run_deferred_dnd_update(
        hass,
        account,
        EMAIL,
        account["login_obj"],
        lock=lock,
        pending=pending,
        last_run_times=last_run_times,
        tasks={},
        refresh=refresh,
        sleep=_clear_pending,
    )
    refresh.assert_not_awaited()

    # Cooldown still active after waking: loop once, then finish.
    pending = {EMAIL: True}
    last_run_times = {EMAIL: datetime.utcnow() - timedelta(seconds=1)}
    sleep_calls = 0

    async def _sleep_then_finish(_delay):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            last_run_times[EMAIL] = datetime.utcnow()
        else:
            pending[EMAIL] = False

    current = asyncio.current_task()
    tasks = {EMAIL: current}
    with patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(seconds=60)):
        await alexa_media._run_deferred_dnd_update(
            hass,
            account,
            EMAIL,
            account["login_obj"],
            lock=lock,
            pending=pending,
            last_run_times=last_run_times,
            tasks=tasks,
            refresh=refresh,
            sleep=_sleep_then_finish,
        )
    assert sleep_calls >= 2
    assert EMAIL not in tasks
    refresh.assert_not_awaited()

    # Missing login object skips the refresh.
    pending = {EMAIL: True}
    account["login_obj"] = None
    await alexa_media._run_deferred_dnd_update(
        hass,
        account,
        EMAIL,
        None,
        lock=lock,
        pending=pending,
        last_run_times={},
        tasks={},
        refresh=refresh,
    )
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_last_called_metrics_cancel_and_error_paths():
    hass = MagicMock()
    login = MagicMock(email=EMAIL)
    metrics = MagicMock()

    with (
        patch.object(alexa_media, "_async_update_last_called_global", AsyncMock()),
        patch.object(alexa_media, "get_metrics", return_value=metrics),
    ):
        await alexa_media._async_update_last_called_background(hass, login, EMAIL)
    metrics.record_boot_stage.assert_called_once()

    with (
        patch.object(
            alexa_media,
            "_async_update_last_called_global",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await alexa_media._async_update_last_called_background(hass, login, EMAIL)

    with (
        patch.object(
            alexa_media,
            "_async_update_last_called_global",
            AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch.object(alexa_media, "get_metrics", return_value=None),
    ):
        await alexa_media._async_update_last_called_background(hass, login, EMAIL)


def test_pop_relogin_listeners_without_account():
    hass = MagicMock()
    with patch.object(alexa_media, "get_account_or_none", return_value=None) as lookup:
        alexa_media._pop_relogin_listeners(hass, EMAIL)
    lookup.assert_called_once_with(hass, EMAIL)


@pytest.mark.asyncio
async def test_update_listener_ignores_entry_without_runtime_data():
    hass = MagicMock()
    entry = MagicMock()
    entry.runtime_data = None
    await alexa_media.update_listener(hass, entry)
    hass.config_entries.async_reload.assert_not_called()


@pytest.mark.asyncio
async def test_unload_aborts_orphaned_unknown_config_flow(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    account = AlexaRuntimeData(config_entry=entry)
    entry.runtime_data = account
    login = _make_login()
    account["login_obj"] = login
    hass.data[DATA_ALEXAMEDIA] = {
        "config_flows": {
            f"{EMAIL} - amazon.com": {
                "context": {"entry_id": entry.entry_id},
                "flow_id": "gone-flow",
            }
        }
    }
    with (
        patch.object(alexa_media, "ALEXA_COMPONENTS", []),
        patch.object(alexa_media, "DEPENDENT_ALEXA_COMPONENTS", []),
        patch.object(alexa_media, "close_connections", AsyncMock()),
        patch.object(
            hass.config_entries.flow,
            "async_abort",
            side_effect=alexa_media.UnknownFlow,
        ) as abort,
    ):
        assert await alexa_media.async_unload_entry(hass, entry)

    abort.assert_called_once_with("gone-flow")
    assert f"{EMAIL} - amazon.com" not in hass.data.get(DATA_ALEXAMEDIA, {}).get(
        "config_flows", {}
    )


@pytest.mark.asyncio
async def test_retire_runtime_account_cancels_tasks_and_swallows_close_errors():
    entry = _entry()
    cancel_seen = asyncio.Event()

    async def _wait_forever():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            raise

    task = asyncio.create_task(_wait_forever())
    await asyncio.sleep(0)
    login = MagicMock()
    login.close = AsyncMock(side_effect=RuntimeError("close failed"))
    account = AlexaRuntimeData(login_obj=login, config_entry=entry)
    account["deferred_dnd_tasks"] = {task}
    entry.runtime_data = account

    await alexa_media._retire_runtime_account(MagicMock(), EMAIL, entry)

    assert cancel_seen.is_set()
    assert account["deferred_dnd_tasks"] == set()
    assert entry.runtime_data is None
    login.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_remove_entry_fallback_cookie_delete_error_is_logged(hass, caplog):
    from pathlib import Path

    entry = _entry()
    entry.add_to_hass(hass)
    cookie = Path(hass.config.path(f".storage/{DOMAIN}.{EMAIL}.cookies"))
    cookie.parent.mkdir(parents=True, exist_ok=True)
    cookie.write_text("{}")

    class _NoDeleteLogin:
        delete_cookiefile = None

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    with (
        patch.object(alexa_media, "AlexaLogin", _NoDeleteLogin),
        patch.object(
            alexa_media,
            "alexapy_delete_cookie",
            AsyncMock(side_effect=OSError("denied")),
        ),
    ):
        assert await alexa_media.async_remove_entry(hass, entry)
    assert cookie.exists()
    assert "alexapy_delete_cookie() exception" in caplog.text


@pytest.mark.asyncio
async def test_login_status_reports_elapsed_and_handles_orphaned_flow():
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {"config_flows": {}, "in_progress": []}}
    login = MagicMock(email=EMAIL, url="https://alexa.amazon.com")
    login.status = {"login_successful": False}
    login.stats = {
        "login_timestamp": datetime.now() - timedelta(seconds=5),
        "api_calls": 3,
    }
    entry = MagicMock(
        data={
            "email": EMAIL,
            "password": "secret",  # noqa: S105  # nosec B105
            "url": "amazon.com",
        },
        options={},
    )
    flow_key = f"{EMAIL} - amazon.com"
    hass.data[DATA_ALEXAMEDIA]["config_flows"][flow_key] = {"flow_id": "old-flow"}
    entry.async_get_active_flows.return_value = iter(())

    with (
        patch.object(
            alexa_media, "async_create_persistent_notification"
        ) as notification,
        patch.object(alexa_media, "in_progress_instances", return_value=[]),
    ):
        result = await alexa_media.test_login_status(hass, entry, login)

    assert result is False
    assert "Relogin required after" in notification.call_args.kwargs["message"]
    hass.config_entries.flow.async_abort.assert_called_once_with("old-flow")
    assert hass.data[DATA_ALEXAMEDIA]["config_flows"][flow_key] is None
    entry.async_start_reauth.assert_called_once()


@pytest.mark.asyncio
async def test_login_status_returns_false_when_flow_already_in_progress():
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {"config_flows": {}, "in_progress": []}}
    login = MagicMock(email=EMAIL, url="amazon.com")
    login.status = {"login_successful": False}
    login.stats = {"login_timestamp": datetime(1, 1, 1), "api_calls": 0}
    entry = MagicMock(
        data={"email": EMAIL, "password": "secret", "url": "amazon.com"},  # nosec B105
        options={},
    )
    flow_key = f"{EMAIL} - amazon.com"
    hass.data[DATA_ALEXAMEDIA]["config_flows"][flow_key] = {"flow_id": "live-flow"}

    with (
        patch.object(alexa_media, "async_create_persistent_notification"),
        patch.object(alexa_media, "in_progress_instances", return_value=["live-flow"]),
    ):
        assert await alexa_media.test_login_status(hass, entry, login) is False

    hass.config_entries.flow.async_abort.assert_not_called()
    entry.async_start_reauth.assert_not_called()


@pytest.mark.asyncio
async def test_login_status_handles_no_active_flow_after_reauth_start():
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {"config_flows": {}}}
    login = MagicMock(email=EMAIL, url="amazon.com")
    login.status = {"login_successful": False}
    login.stats = {"login_timestamp": datetime(1, 1, 1), "api_calls": 0}
    entry = MagicMock(
        data={"email": EMAIL, "password": "secret", "url": "amazon.com"},  # nosec B105
        options={},
    )
    entry.async_get_active_flows.return_value = iter(())

    with patch.object(alexa_media, "async_create_persistent_notification"):
        assert await alexa_media.test_login_status(hass, entry, login) is False

    entry.async_start_reauth.assert_called_once()


@pytest.mark.asyncio
async def test_update_last_called_closure_fetch_and_failure_paths(hass):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    update_last_called = _captured_update_last_called(account)
    valid = {
        "serialNumber": ECHO,
        "timestamp": 1_780_000_000_000,
        "summary": "turn on lights",
        "response": "",
    }

    # Explicit invalid summary is ignored before any API call.
    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        await update_last_called(login, {"summary": "!!!", "response": ""})
        history.assert_not_awaited()

    # No account record falls back to a direct API read.
    with (
        patch.object(alexa_media, "get_account_or_none", return_value=None),
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=valid),
        ) as history,
        patch.object(alexa_media, "async_dispatcher_send"),
    ):
        await update_last_called(login)
    history.assert_awaited_once_with(login)
    assert account["last_called"] == valid

    # Cooldown prevents the API call and returns early.
    account["last_called_probe_backoff_s"] = 30.0
    account["last_called_probe_next_allowed"] = 1e18
    with patch.object(
        alexa_media.AlexaAPI, "get_last_device_serial", AsyncMock()
    ) as history:
        await update_last_called(login)
        history.assert_not_awaited()
    account["last_called_probe_backoff_s"] = 0.0
    account["last_called_probe_next_allowed"] = 0.0

    error_cases = [
        (AlexapyTooManyRequestsError("rate"), False),
        (AlexapyLoginError("login"), True),
        (AlexapyConnectionError("down"), False),
        (TypeError("bad"), False),
        ("not-a-dict", False),
        ({"serialNumber": ECHO, "summary": "!!!"}, False),
    ]
    for effect, reports in error_cases:
        account["last_called_probe_backoff_s"] = 0.0
        account["last_called_probe_next_allowed"] = 0.0
        history = (
            AsyncMock(side_effect=effect)
            if isinstance(effect, BaseException)
            else AsyncMock(return_value=effect)
        )
        with (
            patch.object(alexa_media.AlexaAPI, "get_last_device_serial", history),
            patch.object(alexa_media, "report_relogin_required") as report,
            patch.object(alexa_media, "async_dispatcher_send") as dispatch,
        ):
            await update_last_called(login)
        assert report.called is reports
        dispatch.assert_not_called()

    # Cancellation is propagated unchanged.
    account["last_called_probe_backoff_s"] = 0.0
    account["last_called_probe_next_allowed"] = 0.0
    with patch.object(
        alexa_media.AlexaAPI,
        "get_last_device_serial",
        AsyncMock(side_effect=asyncio.CancelledError),
    ):
        with pytest.raises(asyncio.CancelledError):
            await update_last_called(login)
    await captured.close()


@pytest.mark.asyncio
async def test_refresh_dnd_handles_timeout_error_and_missing_payload(hass):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    hook = account["refresh_dnd_for_last_called"]
    payload = {"summary": "turn off do not disturb", "response": ""}
    attempts = 0

    async def _dnd_results(_login):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await _timed_out()
        if attempts == 2:
            raise RuntimeError("boom")
        return {}

    with (
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            alexa_media.AlexaAPI,
            "get_dnd_state",
            AsyncMock(side_effect=_dnd_results),
        ) as get_dnd,
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await hook(login, payload)
        await hook(login, payload)
        await hook(login, payload)

    assert get_dnd.await_count == 3
    dispatch.assert_not_called()

    # Stopped updates return without calling the API.
    account["dnd_updates_stopped"] = True
    with (
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(alexa_media.AlexaAPI, "get_dnd_state", AsyncMock()) as get_dnd,
    ):
        await hook(login, payload)
    get_dnd.assert_not_awaited()
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("still_logged_in", [False, True])
async def test_dnd_login_error_asks_for_a_login_only_when_needed(hass, still_logged_in):
    """A DND read that loses the login reports it once, or restores the login."""
    captured = await capture_setup(hass)
    login = captured.login
    hook = captured.account["refresh_dnd_for_last_called"]
    payload = {"summary": "turn off do not disturb", "response": ""}
    relogins = async_capture_events(hass, "alexa_media_relogin_required")

    async def _signed_out(_login):
        login.status = {"login_successful": False}
        raise AlexapyLoginError("sign-in page")

    async def _test_loggedin():
        if still_logged_in:
            login.status = {"login_successful": True}
        return still_logged_in

    login.test_loggedin = AsyncMock(side_effect=_test_loggedin)
    with (
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(0)),
        patch.object(
            alexa_media.AlexaAPI, "get_dnd_state", AsyncMock(side_effect=_signed_out)
        ) as get_dnd,
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await hook(login, payload)
        await hass.async_block_till_done()
        login.test_loggedin.assert_awaited_once_with()
        assert len(relogins) == (0 if still_logged_in else 1)
        dispatch.assert_not_called()

        # Without a login nothing is read or reported again; with it, DND works.
        get_dnd.reset_mock(side_effect=True)
        get_dnd.return_value = {"doNotDisturbDeviceStatusList": []}
        await hook(login, payload)
        await hass.async_block_till_done()
        assert get_dnd.await_count == dispatch.call_count == int(still_logged_in)
        assert len(relogins) == (0 if still_logged_in else 1)

        login.status = {"login_successful": True}
        dispatch.reset_mock()
        await hook(login, payload)
        dispatch.assert_called_once()
    await captured.close()


@pytest.mark.asyncio
async def test_dnd_throttle_logs_when_deferred_task_already_scheduled(hass):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    hook = account["refresh_dnd_for_last_called"]
    payload = {"summary": "turn off do not disturb", "response": ""}

    with (
        patch.object(alexa_media, "MIN_TIME_BETWEEN_SCANS", timedelta(seconds=60)),
        patch.object(
            alexa_media.AlexaAPI,
            "get_dnd_state",
            AsyncMock(return_value={"doNotDisturbDeviceStatusList": []}),
        ),
    ):
        try:
            await hook(login, payload)
            second = asyncio.create_task(hook(login, payload))
            await second
            # A third call sees the scheduled deferred task and returns.
            await hook(login, payload)
            deferred = list(account.get("deferred_dnd_tasks") or ())
            assert len(deferred) == 1
        finally:
            deferred = list(account.get("deferred_dnd_tasks") or ())
            for task in deferred:
                task.cancel()
            for task in deferred:
                with suppress(asyncio.CancelledError):
                    await task
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up", ["repeat", "edit", "throttled"])
async def test_notifications_refresh_schedule_and_worker_paths(hass, follow_up):
    captured = await capture_setup(hass)
    account = captured.account
    login = captured.login
    schedule = account["schedule_notifications_refresh"]
    run_refresh = _closure_value(schedule, "_run_notifications_refresh")

    notifications = [
        {"deviceSerialNumber": None, "type": "Alarm"},
        {"deviceSerialNumber": ECHO, "type": None, "notificationIndex": "x"},
        {
            "deviceSerialNumber": ECHO,
            "type": "MusicAlarm",
            "notificationIndex": "1",
            "id": f"alarm-{ECHO}-1",
            "musicEntity": "Radio Bielefeld",
            "musicAlarmId": "00000000-0000-4000-8000-000000000001",
            "originalDate": "2026-01-02",
            "originalTime": "07:30",
            "status": "OFF",
            "version": "2",
        },
    ]
    account["notifications"] = {
        ECHO: {
            "Alarm": {"1": {**notifications[-1], "status": "SNOOZED", "version": "1"}}
        }
    }
    events = []

    @callback
    def _record_dismissal(event):
        events.append(event)

    hass.bus.async_listen("alexa_media_alarm_dismissal_event", _record_dismissal)

    # No account: scheduling and running the worker are no-ops.
    with patch.object(alexa_media, "get_account_or_none", return_value=None):
        schedule(hass, EMAIL, device_serial=ECHO, reason="missing")
        await run_refresh(hass, EMAIL)
    assert account.get("notifications_refresh_task") is None
    assert account["notifications_pending"] == set()

    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_notifications(_login):
        if get_notifications.await_count == 2:
            if follow_up == "repeat":
                return notifications
            if follow_up == "throttled":
                return None
            # Only the first response contains the dismissal. The next
            # read already reflects an edit, two versions later.
            return [{**notifications[-1], "version": "4", "originalTime": "08:00"}]
        started.set()
        await release.wait()
        return notifications

    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_notifications",
            AsyncMock(side_effect=_blocking_notifications),
        ) as get_notifications,
        patch.object(alexa_media, "NOTIFY_REFRESH_MAX_RETRIES", 0),
    ):
        schedule(hass, EMAIL, device_serial=ECHO, reason="push")
        first_task = account["notifications_refresh_task"]
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            # A request during the read needs a fresh result from the same worker.
            schedule(hass, EMAIL, device_serial=None, reason="second")
            assert account["notifications_pending"] == {ECHO, "*"}
            release.set()
            await first_task
            assert get_notifications.await_count == 2
            get_notifications.assert_awaited_with(login)
        finally:
            release.set()
            if first_task is not None and not first_task.done():
                first_task.cancel()
                with suppress(asyncio.CancelledError):
                    await first_task

    assert account["notifications_pending"] == set()
    assert account["notifications_retry_count"] == (
        1 if follow_up == "throttled" else 0
    )
    assert account["notifications_refresh_task"] is None
    alarm = account["notifications"][ECHO]["Alarm"]["1"]
    expected_time = "08:00" if follow_up == "edit" else "07:30"
    assert alarm["date_time"] == f"2026-01-02 {expected_time}"
    assert alarm["version"] == ("4" if follow_up == "edit" else "2")
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["device"]["id"] == ECHO
    assert events[0].data["event"]["notificationIndex"] == "1"
    assert events[0].data["event"]["version"] == "2"

    # Exhaustion releases the edit guard without dropping the cached alarm.
    account["notifications_pending"] = {ECHO}
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_notifications",
            AsyncMock(side_effect=RuntimeError("unexpected")),
        ) as get_notifications,
        patch.object(alexa_media, "NOTIFY_REFRESH_MAX_RETRIES", 1),
        patch.object(alexa_media, "NOTIFY_REFRESH_BACKOFF", 0),
    ):
        await run_refresh(hass, EMAIL)
    assert get_notifications.await_count == 2
    assert account["notifications_pending"] == set()
    assert account["notifications"][ECHO]["Alarm"]["1"] is alarm
    assert account["notifications_retry_count"] == 2
    assert account["notifications_refresh_task"] is None

    # A new request during the last read must still get its own attempt.
    async def reschedule(login):
        if read.await_count == 1:
            # Let HA register the eagerly started worker before the next request.
            await asyncio.sleep(0)
            schedule(hass, EMAIL, device_serial=ECHO, reason="update_alarm")
            return None
        return [{**alarm, "version": "6", "originalTime": "08:15"}]

    with (
        patch.object(
            alexa_media.AlexaAPI, "get_notifications", side_effect=reschedule
        ) as read,
        patch.object(alexa_media, "NOTIFY_REFRESH_MAX_RETRIES", 0),
        patch.object(alexa_media, "NOTIFY_REFRESH_BACKOFF", 0),
    ):
        schedule(hass, EMAIL, device_serial=ECHO, reason="push")
        await account["notifications_refresh_task"]
    assert read.await_count == 2
    assert account["notifications_refresh_task"] is None
    assert not account["notifications_pending"]
    assert account["notifications"][ECHO]["Alarm"]["1"]["originalTime"] == "08:15"

    # Missing login returns early without clearing pending.
    account["notifications_pending"] = {ECHO}
    account["login_obj"] = None
    await run_refresh(hass, EMAIL)
    account["login_obj"] = login
    assert account["notifications_pending"] == {ECHO}
    await captured.close()


async def _overlap_notification_reads(
    hass, captured, late, responses, reads_after=0, poll=None
):
    """Let the first read answer last, after all but the final reads_after ones.

    A push refresh that answers last reads again and gets the newest response.
    """
    account = captured.account
    run_refresh = _closure_value(
        account["schedule_notifications_refresh"], "_run_notifications_refresh"
    )
    process_notifications = poll or _closure_value(run_refresh, "process_notifications")
    started = asyncio.Event()
    release = asyncio.Event()
    late_response, *others = responses
    queued = iter(others)
    newest = others[len(others) - reads_after - 1]
    kept = []

    async def _read(_login):
        if not started.is_set():
            started.set()
            await release.wait()
            return late_response
        if release.is_set() and not late_read.done():
            kept.append(account["notifications"] is published)
            return newest
        return next(queued)

    async def _poll():
        account["last_notif_poll"] = 0.0
        await process_notifications(captured.login)

    async def _push():
        account["notifications_pending"].add(ECHO)
        await run_refresh(hass, EMAIL)

    first, second = (_poll, _push) if late == "poll" else (_push, _poll)
    with (
        patch.object(
            alexa_media.AlexaAPI, "get_notifications", AsyncMock(side_effect=_read)
        ) as get_notifications,
        patch.object(alexa_media.asyncio, "sleep", AsyncMock()),
        patch.object(alexa_media, "NOTIFY_REFRESH_BACKOFF", 0),
    ):
        late_read = hass.async_create_task(first())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            for _ in range(len(others) - reads_after):
                await second()
        finally:
            published = account["notifications"]
            release.set()
            await late_read
        for _ in range(reads_after):
            await second()
    await hass.async_block_till_done()
    assert kept == ([True] if late == "push" else [])
    assert get_notifications.await_count == len(responses) + len(kept)
    assert not account["notifications_pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["poll", "push"])
async def test_late_notifications_response_does_not_replace_a_newer_one(hass, late):
    """The poll and the push refresh can overlap; the newest request wins."""
    captured = await capture_setup(hass)

    def _timer(version, remaining):
        return {
            "deviceSerialNumber": ECHO,
            "type": "Timer",
            "notificationIndex": "tea",
            "status": "ON",
            "version": version,
            "remainingTime": remaining,
        }

    await _overlap_notification_reads(
        hass, captured, late, [[_timer("2", 0)], [_timer("5", 60000)]]
    )

    timer = captured.account["notifications"][ECHO]["Timer"]["tea"]
    assert (timer["version"], timer["remainingTime"]) == ("5", 60000)
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meanwhile", "follow_ups", "reads", "off"),
    [
        pytest.param(None, ["3"], 3, True, id="read-again"),
        pytest.param("poll", ["3"], 3, True, id="poll-covers-it"),
        pytest.param("push", ["3"], 3, True, id="push-ends-the-wait"),
        pytest.param("relogin", ["3"], 3, True, id="push-after-a-relogin"),
        pytest.param(None, [None, None, "3"], 5, True, id="throttled"),
        pytest.param(None, [None] * 4, 6, False, id="gives-up"),
    ],
)
async def test_dropped_push_response_is_read_again(
    hass, meanwhile, follow_ups, reads, off
):
    """A later-started poll can miss the change that the dropped response shows."""
    captured = await capture_setup(hass)
    account = captured.account
    schedule = account["schedule_notifications_refresh"]
    process_notifications = _closure_value(
        _closure_value(schedule, "_run_notifications_refresh"), "process_notifications"
    )
    when = dt_util.now() + timedelta(hours=1)

    def _response(version):
        if version is None:
            return None
        return [
            {
                "deviceSerialNumber": ECHO,
                "type": "Alarm",
                "id": "echo-wake",
                "notificationIndex": "wake",
                "status": "OFF" if version == "3" else "ON",
                "version": version,
                "originalDate": when.strftime("%Y-%m-%d"),
                "originalTime": when.strftime("%H:%M:%S.000"),
            }
        ]

    async def _poll():
        account["last_notif_poll"] = 0.0
        assert await process_notifications(captured.login)

    await process_notifications(captured.login, _response("2"))
    client = SimpleNamespace(
        unique_id=ECHO,
        device_serial_number=ECHO,
        assumed_state=False,
        available=True,
        device_name="Echo",
        _timezone=str(dt_util.DEFAULT_TIME_ZONE),
        _login=captured.login,
    )
    sensor = AlarmSensor(client, {}, EMAIL)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities([sensor])
    await hass.async_block_till_done()
    ringing_at = hass.states.get(sensor.entity_id).state
    assert dt_util.parse_datetime(ringing_at) == when.replace(microsecond=0)

    started = asyncio.Event()
    release = asyncio.Event()
    responses = iter(["2", *follow_ups])
    yield_once = asyncio.sleep

    async def _read(_login):
        if not started.is_set():
            started.set()
            await release.wait()
            return _response("3")
        return _response(next(responses))

    with (
        patch.object(
            alexa_media.AlexaAPI, "get_notifications", AsyncMock(side_effect=_read)
        ) as get_notifications,
        patch.object(alexa_media.asyncio, "sleep", AsyncMock()),
    ):
        schedule(hass, EMAIL, device_serial=ECHO)
        worker = account["notifications_refresh_task"]
        await asyncio.wait_for(started.wait(), timeout=1)
        await _poll()
        release.set()
        # An alarm edit is refused while a refresh is pending.
        while account["notifications_pending"]:
            await yield_once(0)
        follow_up_scheduled = not worker.done()
        assert get_notifications.await_count == 2
        assert account["notifications"][ECHO]["Alarm"]["wake"]["version"] == "2"
        if meanwhile == "poll":
            await _poll()
        if meanwhile == "relogin":
            account["coordinator"] = None
            with patch.object(
                integration_test_helpers, "install_account", return_value=account
            ):
                second = await capture_setup(hass)
            assert account["schedule_notifications_refresh"] is not schedule
        if meanwhile in ("push", "relogin"):
            account["schedule_notifications_refresh"](hass, EMAIL, device_serial=ECHO)
        else:
            async_fire_time_changed(
                hass,
                dt_util.utcnow()
                + timedelta(seconds=alexa_media.NOTIFY_REFRESH_BACKOFF + 1),
            )
        await asyncio.wait_for(worker, timeout=1)
    await hass.async_block_till_done()

    alarm = account["notifications"][ECHO]["Alarm"]["wake"]
    assert (alarm["version"], alarm["status"]) == (("3", "OFF") if off else ("2", "ON"))
    state = hass.states.get(sensor.entity_id)
    assert state.state == ("unknown" if off else ringing_at)
    assert state.attributes["dismissed"] is not None
    assert get_notifications.await_count == reads
    assert get_notifications.await_args.args == (account["login_obj"],)
    assert follow_up_scheduled
    assert account["notifications_refresh_task"] is None
    assert not account["notifications_pending"]
    await platform.async_reset()
    if meanwhile == "relogin":
        await second.close()
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["poll", "push"])
@pytest.mark.parametrize(
    ("overlapping", "late_alarm", "after", "expected"),
    [
        pytest.param([("3", "OFF")], ("2", "ON"), ("3", "OFF"), ["3"], id="stale"),
        pytest.param([("2", "ON")], ("3", "OFF"), None, ["3"], id="then-deleted"),
        pytest.param([None], ("3", "OFF"), None, ["3"], id="already-deleted"),
        pytest.param(
            [("4", "OFF")], ("3", "SNOOZED"), ("4", "OFF"), ["4"], id="missed-snooze"
        ),
        pytest.param(
            [("3", "OFF"), ("5", "OFF")],
            ("3", "OFF"),
            ("5", "OFF"),
            ["3"],
            id="already-reported",
        ),
    ],
)
async def test_overlapping_notification_reads_report_each_dismissal_once(
    hass, late, overlapping, late_alarm, after, expected
):
    """Dropping a late response neither loses nor repeats a dismissal."""
    captured = await capture_setup(hass)
    captured.account["notifications"] = {
        ECHO: {"Alarm": {"wake": {"status": "ON", "version": "2"}}}
    }
    dismissals = []

    @callback
    def _record_dismissal(event):
        dismissals.append(event.data["event"]["version"])

    hass.bus.async_listen("alexa_media_alarm_dismissal_event", _record_dismissal)

    def _response(alarm):
        if alarm is None:
            return []
        version, status = alarm
        return [
            {
                "deviceSerialNumber": ECHO,
                "type": "Alarm",
                "notificationIndex": "wake",
                "status": status,
                "version": version,
            }
        ]

    await _overlap_notification_reads(
        hass,
        captured,
        late,
        [_response(alarm) for alarm in (late_alarm, *overlapping, after)],
        reads_after=1,
    )

    assert dismissals == expected
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["poll", "push"])
@pytest.mark.parametrize(
    ("late_status", "newer"),
    [
        pytest.param("ON", [("wake", "5", 2)], id="edited"),
        pytest.param("OFF", [], id="deleted"),
        pytest.param("ON", [("wake", "5", 4), ("gym", "1", 3)], id="other-alarm-next"),
    ],
)
async def test_alarm_sensor_records_a_dismissal_from_a_late_response(
    hass, late, late_status, newer
):
    """The sensor follows the event when the response showing it is dropped."""
    captured = await capture_setup(hass)
    now = dt_util.now()

    def _alarm(index, version, hours, status="ON"):
        when = now + timedelta(hours=hours)
        return {
            "deviceSerialNumber": ECHO,
            "type": "Alarm",
            "id": f"echo-{index}",
            "notificationIndex": index,
            "status": status,
            "version": version,
            "originalDate": when.strftime("%Y-%m-%d"),
            "originalTime": when.strftime("%H:%M:%S.000"),
            "date_time": when.strftime("%Y-%m-%d %H:%M:%S.000"),
        }

    captured.account["notifications"] = {
        "process_timestamp": dt_util.utcnow(),
        ECHO: {"Alarm": {"wake": _alarm("wake", "2", 1)}},
    }
    client = SimpleNamespace(
        unique_id=ECHO,
        device_serial_number=ECHO,
        assumed_state=False,
        available=True,
        device_name="Echo",
        _timezone=str(dt_util.DEFAULT_TIME_ZONE),
        _login=captured.login,
    )
    sensor = AlarmSensor(client, {}, EMAIL)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities([sensor])
    await hass.async_block_till_done()
    assert sensor._amz_id == "echo-wake"
    assert hass.states.get(sensor.entity_id).attributes["dismissed"] is None
    dismissals = async_capture_events(hass, "alexa_media_alarm_dismissal_event")

    await _overlap_notification_reads(
        hass,
        captured,
        late,
        [[_alarm("wake", "3", 1, late_status)], [_alarm(*alarm) for alarm in newer]],
    )

    assert [event.data["event"]["version"] for event in dismissals] == ["3"]
    assert hass.states.get(sensor.entity_id).attributes["dismissed"] is not None
    alarms = captured.account["notifications"].get(ECHO, {}).get("Alarm", {})
    assert {index: alarm["version"] for index, alarm in alarms.items()} == {
        index: version for index, version, _hours in newer
    }
    await platform.async_reset()
    await captured.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["poll", "push"])
@pytest.mark.parametrize(
    ("newer_tea", "expected"),
    [
        pytest.param(None, ["1"], id="omitted"),
        pytest.param(("1", "ON", 0), ["1"], id="also-at-zero"),
        pytest.param(("2", "ON", 900000), [], id="restarted"),
        pytest.param(("2", "OFF", 0), [], id="canceled"),
        pytest.param(("1", "PAUSED", 900000), [], id="paused"),
    ],
)
async def test_timer_completion_from_a_late_response_fires_once(
    hass, late, newer_tea, expected
):
    """A dropped response can be the only one showing an unselected timer at zero."""
    captured = await capture_setup(hass)

    def _timer(timer_id, version, status, remaining):
        return {
            "deviceSerialNumber": ECHO,
            "type": "Timer",
            "id": timer_id,
            "notificationIndex": timer_id,
            "status": status,
            "version": version,
            "remainingTime": remaining,
        }

    pasta = _timer("pasta", "1", "ON", 600000)
    captured.account["notifications"] = {
        "process_timestamp": dt_util.utcnow(),
        ECHO: {
            "Timer": {"pasta": pasta, "tea": _timer("tea", "1", "ON", 900000)},
        },
    }
    client = SimpleNamespace(
        unique_id=ECHO,
        device_serial_number=ECHO,
        assumed_state=False,
        available=True,
        _login=captured.login,
    )
    sensor = TimerSensor(
        client, captured.account["notifications"][ECHO]["Timer"], EMAIL
    )
    sensor._timestamp = dt_util.utcnow()
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities([sensor])
    await hass.async_block_till_done()
    assert sensor._amz_id == "pasta"
    events = async_capture_events(hass, "alexa_media_notification_event")
    newer = [pasta] if newer_tea is None else [pasta, _timer("tea", *newer_tea)]

    await _overlap_notification_reads(
        hass,
        captured,
        late,
        [[pasta, _timer("tea", "1", "ON", 0)], newer],
    )

    assert [event.data["event"][1]["version"] for event in events] == expected
    assert [event.data["event"][1]["id"] for event in events] == ["tea"] * len(expected)
    timers = captured.account["notifications"][ECHO]["Timer"]
    assert set(timers) == {timer["id"] for timer in newer}
    await platform.async_reset()
    await captured.close()


@pytest.mark.asyncio
async def test_edit_of_disabled_alarm_shows_no_activation(hass):
    """Automations see neither the momentary activation nor a dismissal."""
    captured = await capture_setup(hass)
    account = captured.account
    process = _closure_value(
        _closure_value(
            account["schedule_notifications_refresh"], "_run_notifications_refresh"
        ),
        "process_notifications",
    )
    dismissals = []
    hass.bus.async_listen("alexa_media_alarm_dismissal_event", dismissals.append)
    shown = []

    async def read(status, version, started):
        alarm = {
            "deviceSerialNumber": ECHO,
            "type": "Alarm",
            "notificationIndex": "wake",
            "status": status,
            "version": version,
        }
        await process(captured.login, raw_notifications=[alarm], read_started=started)
        shown.append(account["notifications"][ECHO]["Alarm"]["wake"]["status"])

    await read("OFF", "13", 1)
    account["alarms_restored"][ECHO, "wake"] = float("inf")
    await read("ON", "15", 2)
    account["alarms_restored"][ECHO, "wake"] = 4
    await read("ON", "15", 3)
    await read("OFF", "16", 5)
    await read("ON", "18", 6)
    await hass.async_block_till_done()

    assert shown == ["OFF", "OFF", "OFF", "OFF", "ON"]
    assert dismissals == []
    await captured.close()


@pytest.mark.asyncio
async def test_dismissal_is_reported_once_across_a_relogin(hass):
    """A poll from before the relogin can overlap a push refresh from after it."""
    first = await capture_setup(hass)
    account = first.account
    old_poll = _closure_value(
        _closure_value(
            account["schedule_notifications_refresh"], "_run_notifications_refresh"
        ),
        "process_notifications",
    )
    # Without it, the second setup creates and captures its own coordinator.
    account["coordinator"] = None
    with patch.object(
        integration_test_helpers, "install_account", return_value=account
    ):
        second = await capture_setup(hass, login=first.login)
    account["notifications"] = {
        ECHO: {"Alarm": {"wake": {"status": "ON", "version": "2"}}}
    }
    dismissals = []

    @callback
    def _record_dismissal(event):
        dismissals.append(event.data["event"]["version"])

    hass.bus.async_listen("alexa_media_alarm_dismissal_event", _record_dismissal)
    dismissed = {
        "deviceSerialNumber": ECHO,
        "type": "Alarm",
        "notificationIndex": "wake",
        "status": "OFF",
        "version": "3",
    }

    await _overlap_notification_reads(
        hass, second, "poll", [[dict(dismissed)], [dict(dismissed)]], poll=old_poll
    )

    assert dismissals == ["3"]
    await second.close()
    await first.close()


@pytest.mark.asyncio
async def test_superseded_snapshot_names_its_config_entry(hass):
    """Sensors need the sending entry to tell shared-email accounts apart."""
    captured = await capture_setup(hass)
    account = captured.account
    process_notifications = _closure_value(
        _closure_value(
            account["schedule_notifications_refresh"], "_run_notifications_refresh"
        ),
        "process_notifications",
    )
    account["notifications_read_started"] = 2.0
    published = account["notifications"] = {}

    with patch.object(alexa_media, "async_dispatcher_send") as send:
        assert not await process_notifications(captured.login, [], read_started=1.0)

    assert account["notifications"] is published
    assert account["notifications_read_started"] == 2.0
    send.assert_called_once_with(
        hass,
        ANY,
        {
            "superseded_notifications": ANY,
            "config_entry_id": captured.entry.entry_id,
        },
    )
    await captured.close()


def test_live_device_identifiers_excludes_retired_echo_cached_rows():
    """Cached temperature rows for a retired Echo do not keep it live."""
    entry = SimpleNamespace(entry_id="entry", data={"email": EMAIL})
    account = {
        "entities": {},
        "devices": {
            "media_player": {},
            "temperature": [
                {"id": "retired-temp", "device_serial": "RETIRED"},
                {"id": "standalone-temp", "device_serial": "STANDALONE"},
            ],
        },
        "retired_echo_serials": {"RETIRED"},
    }
    identifiers = alexa_media._live_device_identifiers(account, entry, EMAIL)
    assert "RETIRED" not in identifiers
    assert "retired-temp" not in identifiers
    assert "STANDALONE" in identifiers
    assert "standalone-temp" in identifiers


@pytest.mark.asyncio
async def test_async_get_devices_tracks_request_outcome_and_empty_cache():
    """Failed reads report failure and do not leave an authoritative empty cache."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    login = MagicMock(email=EMAIL)
    cache = {}
    outcome = {"ok": False}
    with (
        patch.object(alexa_media.AlexaAPI, "devices", cache),
        patch.object(
            alexa_media.AlexaAPI,
            "_static_request",
            AsyncMock(return_value=object()),
        ),
        patch(
            "custom_components.alexa_media.get_json_value",
            AsyncMock(return_value=([], True)),
        ),
    ):
        assert await alexa_media._async_get_devices(hass, login, outcome) == []
    assert outcome["ok"] is True
    assert cache[EMAIL] == []

    outcome = {"ok": True}
    with (
        patch.object(alexa_media.AlexaAPI, "devices", cache),
        patch.object(
            alexa_media.AlexaAPI, "_static_request", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.alexa_media.get_json_value",
            AsyncMock(return_value=(None, False)),
        ),
    ):
        assert await alexa_media._async_get_devices(hass, login, outcome) == []
    assert outcome["ok"] is False
    assert EMAIL not in cache


@pytest.mark.asyncio
async def test_async_get_devices_maps_transport_errors():
    """Connection errors keep AlexaPy's setup-retry exception mapping."""
    from aiohttp import ClientConnectionError
    from alexapy import AlexapyConnectionError

    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    login = MagicMock(email=EMAIL)
    outcome = {"ok": True}
    with (
        patch.object(alexa_media.AlexaAPI, "devices", {}),
        patch.object(
            alexa_media.AlexaAPI,
            "_static_request",
            AsyncMock(side_effect=ClientConnectionError("boom")),
        ),
        pytest.raises(AlexapyConnectionError),
    ):
        await alexa_media._async_get_devices(hass, login, outcome)
