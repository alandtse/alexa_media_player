"""Tests for the per-alarm switches."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, hide_email
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)
from runtime_test_helpers import install_account

from custom_components.alexa_media import switch
from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.services import AlexaMediaServices

EMAIL = "test@example.com"
SERIAL = "G090XXXXXXXXXXXX"
SIGNAL = f"{DOMAIN}_{hide_email(EMAIL)}"[0:32]
WEEKDAYS = {
    "id": "idx-1",
    "notificationIndex": "idx-1",
    "originalTime": "07:00:00.000",
    "originalDate": "2026-11-02",
    "recurringPattern": "XXXX-WD",
    "status": "ON",
}
ONE_OFF = {
    "id": "idx-2",
    "notificationIndex": "idx-2",
    "originalTime": "06:00:00.000",
    "recurringPattern": None,
    "status": "OFF",
}
WEEKENDS = {
    "id": "idx-3",
    "notificationIndex": "idx-3",
    "originalTime": "09:00:00.000",
    "recurringPattern": "XXXX-WXX-6",
    "rRuleData": {"byWeekDays": ["SA", "SU"]},
    "status": "OFF",
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


@pytest.fixture
def account_dict(hass):
    client = SimpleNamespace(
        unique_id=SERIAL,
        device_serial_number=SERIAL,
        available=True,
        entity_id="media_player.kitchen_echo",
        _login=SimpleNamespace(email=EMAIL),
    )
    account = {"entities": {"media_player": {SERIAL: client}}, "notifications": {}}
    account = install_account(hass, EMAIL, account)
    return account


@pytest.fixture
def entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"email": EMAIL})
    entry.add_to_hass(hass)
    return entry


def snapshot(*alarms):
    return {
        "process_timestamp": dt_util.utcnow(),
        SERIAL: {
            "Alarm": {alarm["notificationIndex"]: dict(alarm) for alarm in alarms}
        },
    }


async def setup_switches(hass, entry):
    platform = MockEntityPlatform(
        hass, domain="switch", platform_name=DOMAIN, platform=switch
    )
    with patch.object(switch, "async_setup_platform", return_value=True):
        assert await platform.async_setup_entry(entry)
    await hass.async_block_till_done()
    return platform


def alarm_entity(hass, index):
    return er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{SERIAL}_alarm_{index}"
    )


async def test_switch_per_repeating_alarm(hass, entry, account_dict):
    """Repeating alarms get a switch, one-offs don't, and gone ones are removed."""
    account_dict["notifications"] = snapshot(WEEKDAYS, ONE_OFF)
    platform = await setup_switches(hass, entry)

    weekdays = alarm_entity(hass, "idx-1")
    assert platform.entities[weekdays].name == "Alarm 07:00"
    assert hass.states.get(weekdays).state == "on"
    assert hass.states.get(weekdays).attributes["days"] == [
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
    ]
    assert alarm_entity(hass, "idx-2") is None

    account_dict["notifications"] = snapshot(ONE_OFF, WEEKENDS)
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()

    assert alarm_entity(hass, "idx-1") is None
    assert [
        state.attributes["alarm_id"] for state in hass.states.async_all("switch")
    ] == ["idx-3"]
    weekends = hass.states.get(alarm_entity(hass, "idx-3"))
    assert weekends.state == "off"
    assert weekends.attributes["days"] == ["sat", "sun"]
    assert weekends.attributes["time"] == "09:00"

    # A switch removed with its alarm comes back if the alarm does.
    account_dict["notifications"] = snapshot(
        {**WEEKDAYS, "status": "SNOOZED"}, WEEKENDS
    )
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()

    assert hass.states.get(alarm_entity(hass, "idx-1")).state == "on"

    # An alarm moved to another time in the Alexa app keeps its switch.
    weekends = alarm_entity(hass, "idx-3")
    account_dict["notifications"] = snapshot(
        WEEKDAYS, {**WEEKENDS, "originalTime": "10:30:00.000"}
    )
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()

    assert alarm_entity(hass, "idx-3") == weekends
    assert platform.entities[weekends].name == "Alarm 10:30"
    assert hass.states.get(weekends).attributes["time"] == "10:30"


async def test_switch_survives_recurrence_edit(hass, entry, account_dict):
    """Keep the original entity and registry settings through a one-off edit."""
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)
    original = alarm_entity(hass, "idx-1")
    registry = er.async_get(hass)
    registry.async_update_entity(original, name="Morning radio")
    for pattern in (None, "XXXX-WD"):
        account_dict["notifications"] = snapshot(
            {**WEEKDAYS, "recurringPattern": pattern}
        )
        async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
        await hass.async_block_till_done()
        assert alarm_entity(hass, "idx-1") == original
        assert registry.async_get(original).name == "Morning radio"
        assert hass.states.get(original).state != "unavailable"


async def test_switch_follows_echo_connection(hass, entry, account_dict):
    """The switch goes unavailable with its Echo and comes back with it."""
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)
    entity_id = alarm_entity(hass, "idx-1")
    client = account_dict["entities"]["media_player"][SERIAL]

    for available, state in ((False, "unavailable"), (True, "on")):
        client.available = available
        async_dispatcher_send(hass, SIGNAL, {"availability_update": True})
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == state


async def test_stale_alarm_switches_removed_on_setup(hass, entry, account_dict):
    """Switches of alarms deleted while Home Assistant was down are removed."""
    registry = er.async_get(hass)
    for unique_id in (f"{SERIAL}_alarm_gone", f"{SERIAL}_do not disturb"):
        registry.async_get_or_create("switch", DOMAIN, unique_id, config_entry=entry)
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)

    assert alarm_entity(hass, "gone") is None
    assert registry.async_get_entity_id("switch", DOMAIN, f"{SERIAL}_do not disturb")
    assert alarm_entity(hass, "idx-1")


async def test_switches_kept_until_notifications_load(hass, entry, account_dict):
    """Nothing is removed before the first notifications fetch."""
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch", DOMAIN, f"{SERIAL}_alarm_idx-1", config_entry=entry
    )
    await setup_switches(hass, entry)

    assert alarm_entity(hass, "idx-1")


async def test_switches_kept_when_another_entry_refreshes_first(
    hass, entry, account_dict
):
    """Another entry of the same email can send the signal before this entry
    has its notifications; its switches are kept."""
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch", DOMAIN, f"{SERIAL}_alarm_idx-1", config_entry=entry
    )
    await setup_switches(hass, entry)

    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()

    assert alarm_entity(hass, "idx-1")


async def test_switches_wait_for_media_player(hass, entry, account_dict):
    """An Echo whose media player isn't added yet gets its switches once it is."""
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch", DOMAIN, f"{SERIAL}_alarm_idx-1", config_entry=entry
    )
    client = account_dict["entities"]["media_player"][SERIAL]
    entity_id, client.entity_id = client.entity_id, None
    account_dict["notifications"] = snapshot(WEEKDAYS)
    platform = await setup_switches(hass, entry)

    assert alarm_entity(hass, "idx-1")
    assert not platform.entities

    client.entity_id = entity_id
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()
    assert hass.states.get(alarm_entity(hass, "idx-1")).state == "on"


@pytest.fixture
async def alarm_services(hass, account_dict):
    er.async_get(hass).async_get_or_create(
        "media_player", DOMAIN, SERIAL, suggested_object_id="kitchen_echo"
    )
    account_dict["login_obj"] = MagicMock(email=EMAIL)
    account_dict["config_entry"] = MagicMock(state=ConfigEntryState.LOADED)
    account_dict["devices"] = {"media_player": {SERIAL: {}}}
    services = AlexaMediaServices(
        hass, functions={"schedule_notifications_refresh": MagicMock()}
    )
    with patch.dict(
        AlexaAPI.devices, {EMAIL: [{"serialNumber": SERIAL, "deviceType": "A1"}]}
    ):
        await services.register()
        yield


async def test_turn_alarm_off_and_on(hass, entry, account_dict, alarm_services):
    """The switch goes through the alarm services and shows the change at once."""
    account_dict["notifications"] = snapshot(WEEKDAYS)
    platform = await setup_switches(hass, entry)
    entity_id = alarm_entity(hass, "idx-1")
    alarm_switch = platform.entities[entity_id]

    with (
        patch.object(AlexaAPI, "disable_alarm", AsyncMock(return_value=True)) as off,
        patch.object(AlexaAPI, "enable_alarm", AsyncMock(return_value=True)) as on,
    ):
        await alarm_switch.async_turn_off()
        off.assert_awaited_once_with(account_dict["login_obj"], "idx-1")
        assert hass.states.get(entity_id).state == "off"

        await alarm_switch.async_turn_on()
        assert on.await_args.args[:2] == (account_dict["login_obj"], "idx-1")
        assert hass.states.get(entity_id).state == "on"

    # The next notifications snapshot is the source of truth again.
    account_dict["notifications"] = snapshot({**WEEKDAYS, "status": "OFF"})
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"


async def test_failed_change_keeps_state(hass, entry, account_dict, alarm_services):
    """An error from the alarm service is raised and the state is unchanged."""
    account_dict["notifications"] = snapshot(WEEKDAYS)
    platform = await setup_switches(hass, entry)
    entity_id = alarm_entity(hass, "idx-1")

    with (
        patch.object(AlexaAPI, "disable_alarm", AsyncMock(return_value=False)),
        pytest.raises(HomeAssistantError, match="Amazon refused"),
    ):
        await platform.entities[entity_id].async_turn_off()
    assert hass.states.get(entity_id).state == "on"


async def test_alarms_added_before_media_player_at_startup(hass, entry, account_dict):
    """At startup a known Echo's alarms get switches before its player is added.

    The media players and the switches are set up in parallel, and the first
    notifications refresh can land while the players are still being added.
    Nothing refreshes the notifications again for a while, so the switches
    the registry restored would stay unavailable until then.
    """
    client = account_dict["entities"]["media_player"][SERIAL]
    client.entity_id = None
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    await setup_switches(hass, entry)

    account_dict["notifications"] = snapshot(WEEKDAYS)
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()

    weekdays = alarm_entity(hass, "idx-1")
    assert weekdays is not None
    assert hass.states.get(weekdays).state == "on"


async def test_alarms_snapshot_before_switch_setup(hass, entry, account_dict):
    """A snapshot that is already there when the switches are set up is used."""
    account_dict["entities"]["media_player"][SERIAL].entity_id = None
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)

    assert hass.states.get(alarm_entity(hass, "idx-1")).state == "on"


async def test_new_echo_alarms_wait_for_its_device(hass, entry, account_dict):
    """An Echo with no device yet gets its switches once its player is added."""
    client = account_dict["entities"]["media_player"][SERIAL]
    client.entity_id = None
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)
    assert alarm_entity(hass, "idx-1") is None

    client.entity_id = "media_player.kitchen_echo"
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()
    assert alarm_entity(hass, "idx-1") is not None


async def test_toggle_before_media_player_added(hass, entry, account_dict):
    """Toggling an alarm whose player isn't added yet fails with a reason."""
    client = account_dict["entities"]["media_player"][SERIAL]
    client.entity_id = None
    client.device_name = "Kitchen Echo"
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    account_dict["notifications"] = snapshot(WEEKDAYS)
    platform = await setup_switches(hass, entry)
    alarm = platform.entities[alarm_entity(hass, "idx-1")]

    with pytest.raises(HomeAssistantError, match="not loaded yet"):
        await alarm.async_turn_off()


async def test_reused_index_does_not_retarget_switch(hass, entry, account_dict):
    account_dict["notifications"] = snapshot(WEEKDAYS)
    platform = await setup_switches(hass, entry)
    entity = platform.entities[alarm_entity(hass, "idx-1")]
    account_dict["notifications"] = snapshot(
        {**ONE_OFF, "notificationIndex": "idx-1", "id": "other"}
    )
    assert not entity.available
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()
    assert alarm_entity(hass, "idx-1") is None


@pytest.mark.parametrize("matching", [True, False])
async def test_retained_switch_after_reload(hass, entry, account_dict, matching):
    registry = er.async_get(hass)
    saved = registry.async_get_or_create(
        "switch", DOMAIN, f"{SERIAL}_alarm_idx-1", config_entry=entry
    )
    registry.async_update_entity_options(
        saved.entity_id, DOMAIN, {"alarm_id": "original"}
    )
    account_dict["notifications"] = snapshot(
        {
            **ONE_OFF,
            "notificationIndex": "idx-1",
            "id": "original" if matching else "new",
        }
    )
    platform = await setup_switches(hass, entry)
    entity_id = alarm_entity(hass, "idx-1")
    assert bool(entity_id) is matching
    if matching:
        assert platform.entities[entity_id].available


async def test_disabled_alarm_identity(hass, entry, account_dict):
    """Discovery stores identity without the entity being added to HA."""
    registry = er.async_get(hass)
    saved = registry.async_get_or_create(
        "switch",
        DOMAIN,
        f"{SERIAL}_alarm_idx-1",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    registry.async_update_entity(saved.entity_id, name="Morning radio")
    account_dict["notifications"] = snapshot(WEEKDAYS)
    await setup_switches(hass, entry)
    tracked = registry.async_get(saved.entity_id)
    assert tracked.options[DOMAIN]["alarm_id"] == WEEKDAYS["id"]
    assert tracked.disabled_by == er.RegistryEntryDisabler.USER
    assert tracked.name == "Morning radio"


@pytest.mark.parametrize("identity", [None, "", " ", False, []])
async def test_incomplete_alarm_identity(hass, entry, account_dict, identity):
    """An incomplete snapshot must not erase a customized, disabled switch."""
    registry = er.async_get(hass)
    saved = registry.async_get_or_create(
        "switch",
        DOMAIN,
        f"{SERIAL}_alarm_idx-1",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    registry.async_update_entity(saved.entity_id, name="Morning radio")
    options = {"alarm_id": WEEKDAYS["id"], "other": 1}
    registry.async_update_entity_options(saved.entity_id, DOMAIN, options)
    account_dict["notifications"] = snapshot({**WEEKDAYS, "id": identity})
    await setup_switches(hass, entry)
    for record in (WEEKDAYS, {**WEEKDAYS, "id": identity}):
        tracked = registry.async_get(saved.entity_id)
        assert tracked is not None
        assert tracked.options[DOMAIN] == options
        assert tracked.disabled_by == er.RegistryEntryDisabler.USER
        assert tracked.name == "Morning radio"
        account_dict["notifications"] = snapshot(record)
        async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
        await hass.async_block_till_done()
    assert registry.async_get(saved.entity_id).options[DOMAIN] == options


async def test_legacy_switch_learns_identity(hass, entry, account_dict):
    account_dict["notifications"] = snapshot({**WEEKDAYS, "id": None})
    platform = await setup_switches(hass, entry)
    uid = alarm_entity(hass, "idx-1")
    entity = platform.entities[uid]
    account_dict["notifications"] = snapshot(WEEKDAYS)
    async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
    await hass.async_block_till_done()
    assert entity.available
    assert entity.alarm_identity == WEEKDAYS["id"]
    assert (
        er.async_get(hass).async_get(uid).options[DOMAIN]["alarm_id"] == WEEKDAYS["id"]
    )


async def test_index_only_switch_matches_missing_ids(hass, entry, account_dict):
    account_dict["notifications"] = snapshot({**WEEKDAYS, "id": None})
    platform = await setup_switches(hass, entry)
    entity = platform.entities[alarm_entity(hass, "idx-1")]
    for identity in ("", " ", False, [], None):
        account_dict["notifications"] = snapshot({**WEEKDAYS, "id": identity})
        async_dispatcher_send(hass, SIGNAL, {"notifications_refreshed": True})
        await hass.async_block_till_done()
        assert entity.available
