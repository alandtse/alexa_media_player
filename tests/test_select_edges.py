"""Edge-case tests for Amazon Kids and alarm sound select entities."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_URL
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media import select as select_module
from custom_components.alexa_media.amazon_kids import OPTION_NONE, AmazonKidsState
from custom_components.alexa_media.const import DATA_ALEXAMEDIA, DOMAIN as ALEXA_DOMAIN
from custom_components.alexa_media.select import (
    AlexaAlarmSoundSelect,
    AmazonKidsChildSelect,
    async_setup_entry,
    async_setup_platform,
    async_unload_entry,
)

EMAIL = "test@example.com"  # noqa: S105


def make_account(login, media_players=None, devices=None, selects=None):
    """Return runtime account values for a platform setup test."""
    return {
        "login_obj": login,
        "devices": {"media_player": devices or {}},
        "entities": {
            "media_player": media_players or {},
            "select": selects if selects is not None else [],
        },
        "options": {},
    }


def make_media_client(login, serial, unique_id):
    client = MagicMock()
    client._login = login
    client.device_serial_number = serial
    client.unique_id = unique_id
    client.available = True
    return client


@pytest.mark.asyncio
async def test_setup_requires_account():
    """No config or discovery account raises ConfigEntryNotReady."""
    hass = MagicMock()
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_platform(hass, {}, MagicMock(), discovery_info=None)


@pytest.mark.asyncio
async def test_setup_uses_discovery_config_and_url(monkeypatch):
    """Discovery provides both the account email and marketplace URL."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.co.uk")
    account = make_account(login)
    runtime = install_account(hass, EMAIL, account, url="amazon.co.uk")
    lookups = []

    real_get_account = select_module.get_account

    def _get_account(hass, email, url=None):
        lookups.append((email, url))
        return real_get_account(hass, email, url)

    monkeypatch.setattr(select_module, "get_account", _get_account)
    result = await async_setup_platform(
        hass,
        {},
        MagicMock(),
        discovery_info={"config": {CONF_EMAIL: EMAIL, CONF_URL: "amazon.co.uk"}},
    )

    assert result is True
    assert lookups == [(EMAIL, "amazon.co.uk")]
    assert isinstance(runtime["amazon_kids"], AmazonKidsState)


@pytest.mark.asyncio
async def test_setup_skips_non_kids_and_incomplete_devices_and_adds_kids_select():
    """Only supported, complete Echo devices get an Amazon Kids select."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = make_media_client(login, "KIDS-SERIAL", "KIDS-UID")
    account = make_account(
        login,
        media_players={
            "KIDS-SERIAL": client,
            "IGNORED": make_media_client(login, "IGNORED-SERIAL", "IGNORED-UID"),
            "NOTYPE": make_media_client(login, "NOTYPE-SERIAL", "NOTYPE-UID"),
        },
        devices={
            "IGNORED": {"deviceFamily": "TABLET", "deviceType": "TABLET"},
            "NOTYPE": {"deviceFamily": "ECHO"},
            "NOCLIENT": {"deviceFamily": "ECHO", "deviceType": "echo"},
            "KIDS-SERIAL": {
                "deviceFamily": "ECHO",
                "deviceType": "echo",
                "capabilities": [],
            },
        },
    )
    runtime = install_account(hass, EMAIL, account)

    kids_state = MagicMock()
    kids_state.async_start = AsyncMock()
    added = []

    async def add_when_dashboard(callback):
        return await callback()

    kids_state.async_add_when_dashboard = AsyncMock(side_effect=add_when_dashboard)
    add_callback = MagicMock()

    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=True
        ) as add,
    ):
        result = await async_setup_platform(hass, {"email": EMAIL}, add_callback)

    assert result is True
    kids_state.track.assert_called_once_with("KIDS-SERIAL", "echo")
    kids_state.async_start.assert_awaited_once_with()
    assert add.await_count == 1
    assert add.await_args.args[2] is add_callback
    assert len(add.await_args.args[1]) == 1
    select_entity = add.await_args.args[1][0]
    added.append(select_entity)
    assert isinstance(select_entity, AmazonKidsChildSelect)
    assert select_entity.unique_id == "KIDS-UID_amazon_kids_profile"
    assert runtime["entities"]["select"] == added

    add.reset_mock()
    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=True
        ) as add_again,
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, add_callback)
    add_again.assert_not_awaited()
    assert runtime["entities"]["select"] == added


@pytest.mark.asyncio
async def test_setup_kids_select_failure_does_not_record_entity():
    """A rejected kids select stays out of runtime storage for a later retry."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = make_media_client(login, "KIDS-SERIAL", "KIDS-UID")
    account = make_account(
        login,
        media_players={"KIDS-SERIAL": client},
        devices={
            "KIDS-SERIAL": {
                "deviceFamily": "ECHO",
                "deviceType": "echo",
                "capabilities": [],
            }
        },
    )
    runtime = install_account(hass, EMAIL, account)
    kids_state = MagicMock()
    kids_state.async_start = AsyncMock()

    async def add_when_dashboard(callback):
        return await callback()

    kids_state.async_add_when_dashboard = AsyncMock(side_effect=add_when_dashboard)
    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=False
        ),
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, MagicMock()) is False
    assert runtime["entities"]["select"] == []


@pytest.mark.asyncio
async def test_deferred_kids_select_rejects_retired_and_replaced_clients():
    """A delayed dashboard callback only adds the current Echo client."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    old_client = make_media_client(login, "KIDS-SERIAL", "OLD-UID")
    account = make_account(
        login,
        media_players={"KIDS-SERIAL": old_client},
        devices={
            "KIDS-SERIAL": {
                "deviceFamily": "ECHO",
                "deviceType": "echo",
                "capabilities": [],
            }
        },
    )
    runtime = install_account(hass, EMAIL, account)
    kids_state = MagicMock()
    kids_state.async_start = AsyncMock()
    waiters = []

    async def add_when_dashboard(callback):
        waiters.append(callback)
        return True

    kids_state.async_add_when_dashboard = AsyncMock(side_effect=add_when_dashboard)
    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=True
        ) as add,
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, MagicMock())
        assert add.await_count == 0
        runtime["entities"]["media_player"].pop("KIDS-SERIAL")
        runtime["devices"]["media_player"].pop("KIDS-SERIAL")
        assert await waiters[0]() is True
        add.assert_not_awaited()
        new_client = make_media_client(login, "KIDS-SERIAL", "NEW-UID")
        runtime["entities"]["media_player"]["KIDS-SERIAL"] = new_client
        runtime["devices"]["media_player"]["KIDS-SERIAL"] = {
            "deviceFamily": "ECHO",
            "deviceType": "echo",
            "capabilities": [],
        }
        assert await waiters[0]() is True
        add.assert_not_awaited()
        assert await async_setup_platform(hass, {"email": EMAIL}, MagicMock())
        assert await waiters[-1]() is True
        assert add.await_count == 1
        submitted = add.await_args.args[1]
        assert [entity.unique_id for entity in submitted] == [
            "NEW-UID_amazon_kids_profile"
        ]
        assert runtime["entities"]["select"] == submitted


@pytest.mark.asyncio
async def test_setup_adds_alarm_sound_selects_and_reports_add_failure():
    """An alarm sound select is added, and an add failure returns False."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = make_media_client(login, "SOUND-SERIAL", "SOUND-UID")
    account = make_account(
        login,
        media_players={"S1": client},
        devices={
            "S1": {
                "deviceFamily": "TABLET",
                "deviceType": "X",
                "capabilities": ["CUSTOM_ALARM_TONE"],
            }
        },
    )
    runtime = install_account(hass, EMAIL, account)
    kids_state = MagicMock()
    add_callback = MagicMock()

    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=True
        ) as add,
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, add_callback)

    added = add.await_args.args[1]
    assert [entity.unique_id for entity in added] == ["SOUND-UID_alarm_sound"]
    assert runtime["entities"]["select"] == added

    hass2 = MagicMock()
    account2 = make_account(
        login,
        media_players={"S1": client},
        devices={
            "S1": {
                "deviceFamily": "TABLET",
                "deviceType": "X",
                "capabilities": ["CUSTOM_ALARM_TONE"],
            }
        },
    )
    runtime2 = install_account(hass2, EMAIL, account2)
    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=False
        ) as add_failed,
    ):
        assert await async_setup_platform(hass2, {"email": EMAIL}, MagicMock()) is False
    add_failed.assert_awaited_once()
    assert runtime2["entities"]["select"] == []


@pytest.mark.asyncio
async def test_setup_skips_existing_alarm_sound_select():
    """A select listed in runtime entities is not added a second time."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = make_media_client(login, "SOUND-SERIAL", "SOUND-UID")
    existing = MagicMock()
    existing.unique_id = "SOUND-UID_alarm_sound"
    account = make_account(
        login,
        media_players={"S1": client},
        devices={
            "S1": {
                "deviceFamily": "TABLET",
                "deviceType": "X",
                "capabilities": ["CUSTOM_ALARM_TONE"],
            }
        },
        selects=[existing],
    )
    runtime = install_account(hass, EMAIL, account)
    kids_state = MagicMock()

    with (
        patch.object(select_module, "async_get_state", return_value=kids_state),
        patch.object(
            select_module, "add_devices", new_callable=AsyncMock, return_value=True
        ) as add,
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, MagicMock())

    add.assert_not_awaited()
    assert runtime["entities"]["select"] == [existing]


@pytest.mark.asyncio
async def test_setup_entry_passes_effective_config():
    """Config entry setup merges data and options before platform setup."""
    hass = MagicMock()
    add_devices_callback = MagicMock()
    entry = SimpleNamespace(
        data={CONF_EMAIL: EMAIL, CONF_URL: "amazon.com", "retained": "yes"},
        options={"include_devices": "Kitchen", "unknown": "drop"},
    )

    with patch.object(
        select_module, "async_setup_platform", new_callable=AsyncMock, return_value=True
    ) as setup:
        assert await async_setup_entry(hass, entry, add_devices_callback) is True

    setup.assert_awaited_once()
    args = setup.await_args.args
    assert args[0] is hass
    assert args[1]["email"] == EMAIL
    assert args[1]["retained"] == "yes"
    assert args[1]["include_devices"] == "Kitchen"
    assert "unknown" not in args[1]
    assert args[2] is add_devices_callback
    assert setup.await_args.kwargs == {"discovery_info": None}


@pytest.mark.asyncio
async def test_unload_removes_all_select_entities():
    """Unload awaits async_remove for every select on the account."""
    hass = MagicMock()
    first = MagicMock()
    second = MagicMock()
    first.async_remove = AsyncMock()
    second.async_remove = AsyncMock()
    runtime = install_account(hass, EMAIL, {"entities": {"select": [first, second]}})

    assert await async_unload_entry(hass, runtime.config_entry) is True
    first.async_remove.assert_awaited_once_with()
    second.async_remove.assert_awaited_once_with()


def make_kids_select():
    """Create a child select backed by a real shared Amazon Kids state."""
    kids = AmazonKidsState(MagicMock(), MagicMock(email=EMAIL))
    kids.track("KIDS-SERIAL", "echo")
    client = make_media_client(
        login := MagicMock(email=EMAIL), "KIDS-SERIAL", "KIDS-UID"
    )
    return (
        AmazonKidsChildSelect(kids, login, client, "echo"),
        kids,
        client,
        login,
    )


def test_kids_select_properties_and_states():
    """Options, current option and availability reflect the shared state."""
    entity, kids, _client, _login = make_kids_select()
    assert entity.unique_id == "KIDS-UID_amazon_kids_profile"
    assert entity.device_info == {"identifiers": {(DATA_ALEXAMEDIA, "KIDS-UID")}}
    assert entity.available is False
    assert entity.current_option is None

    kids._set_children(
        [
            {"directedId": "child-1", "firstName": "Alice"},
            {"directedId": "child-2", "firstName": "Bob"},
        ]
    )
    assert entity.options == ["Alice", "Bob", OPTION_NONE]

    kids.devices["KIDS-SERIAL"] = {"kids": False, "child": None, "last_child": None}
    assert entity.available is True
    assert entity.current_option == OPTION_NONE

    kids.devices["KIDS-SERIAL"] = {
        "kids": True,
        "child": "child-2",
        "last_child": "child-2",
    }
    assert entity.current_option == "Bob"

    kids.devices["KIDS-SERIAL"] = {
        "kids": True,
        "child": "unknown-child",
        "last_child": "unknown-child",
    }
    assert entity.current_option is None


@pytest.mark.asyncio
async def test_kids_select_subscribes_and_unsubscribes_updates():
    """Adding to hass registers a listener; the remove callback drops it."""
    entity, kids, _client, _login = make_kids_select()
    before = len(kids._listeners)

    await entity.async_added_to_hass()

    assert len(kids._listeners) == before + 1
    assert entity.async_write_ha_state in kids._listeners
    assert len(entity._on_remove) == 1
    entity._on_remove[0]()
    assert entity.async_write_ha_state not in kids._listeners


@pytest.mark.asyncio
async def test_kids_select_option_none_disables_and_refreshes():
    """Selecting None disables child mode and refreshes the shared state."""
    entity, kids, _client, login = make_kids_select()
    order = []
    kids.async_refresh = AsyncMock(side_effect=lambda: order.append("refresh"))
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.disable_child_mode",
            new_callable=AsyncMock,
            side_effect=lambda *args: order.append(("disable", args)),
        ) as disable,
        patch(
            "custom_components.alexa_media.select.AlexaAPI.enable_child_mode",
            new_callable=AsyncMock,
        ) as enable,
    ):
        await entity.async_select_option(OPTION_NONE)

    assert order == [("disable", (login, "KIDS-SERIAL", "echo")), "refresh"]
    disable.assert_awaited_once_with(login, "KIDS-SERIAL", "echo")
    enable.assert_not_awaited()
    kids.async_refresh.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_kids_select_option_known_child_enables_and_refreshes():
    """Selecting a child enables child mode with its directed id."""
    entity, kids, _client, login = make_kids_select()
    kids._set_children([{"directedId": "child-id", "firstName": "Alice"}])
    order = []
    kids.async_refresh = AsyncMock(side_effect=lambda: order.append("refresh"))
    with patch(
        "custom_components.alexa_media.select.AlexaAPI.enable_child_mode",
        new_callable=AsyncMock,
        side_effect=lambda *args: order.append(("enable", args)),
    ) as enable:
        await entity.async_select_option("Alice")

    assert order == [
        ("enable", (login, "KIDS-SERIAL", "echo", "child-id")),
        "refresh",
    ]
    enable.assert_awaited_once_with(login, "KIDS-SERIAL", "echo", "child-id")
    kids.async_refresh.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_kids_select_option_unknown_child_raises():
    """An unknown child profile raises and changes nothing."""
    entity, kids, _client, _login = make_kids_select()
    kids.async_refresh = AsyncMock()
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.enable_child_mode",
            new_callable=AsyncMock,
        ) as enable,
        pytest.raises(
            HomeAssistantError, match="Unknown Amazon Kids child profile: Ghost"
        ),
    ):
        await entity.async_select_option("Ghost")

    enable.assert_not_awaited()
    kids.async_refresh.assert_not_awaited()


def make_alarm_select(device=None):
    """Create an alarm sound select with an installed account."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    client = make_media_client(login, "SOUND-SERIAL", "SOUND-UID")
    client.device_name = "Kitchen Echo"
    device_data = (
        device
        if device is not None
        else {"deviceType": "TYPE", "softwareVersion": "123"}
    )
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": login,
            "devices": {"media_player": {"SOUND-SERIAL": device_data}},
            "entities": {"media_player": {}},
            "options": {},
        },
        url="amazon.com",
    )
    entity = AlexaAlarmSoundSelect(client)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    return entity, client, login, hass


def test_alarm_select_init_properties_and_device_lookup():
    """The alarm select initializes identity, device info and availability."""
    entity, client, _login, _hass = make_alarm_select()
    assert entity.unique_id == "SOUND-UID_alarm_sound"
    assert entity.device_info == {"identifiers": {(ALEXA_DOMAIN, "SOUND-UID")}}
    assert entity._sounds == {}
    assert entity.options == []
    assert entity.current_option is None
    assert entity.available is False

    client.available = False
    entity._sounds = {"s1": "One"}
    assert entity.available is False
    client.available = True
    assert entity.available is True
    assert entity._device == {"deviceType": "TYPE", "softwareVersion": "123"}

    client.device_serial_number = "MISSING"
    assert entity._device == {}


@pytest.mark.asyncio
async def test_alarm_select_added_to_hass_schedules_update():
    """Adding the entity schedules an immediate state update."""
    entity, _client, _login, _hass = make_alarm_select()
    entity.async_schedule_update_ha_state = MagicMock()

    await entity.async_added_to_hass()

    entity.async_schedule_update_ha_state.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_alarm_select_update_handles_incomplete_sound_data():
    """Sounds without ids or names are skipped; repeated polls reuse the list."""
    entity, _client, login, _hass = make_alarm_select(device={"deviceType": "TYPE"})
    sounds = [
        {"id": "s1", "displayName": "One"},
        {"id": "", "displayName": "Missing Id"},
        {"id": "s2", "displayName": ""},
        {"displayName": "No Id Key"},
    ]
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
            return_value=sounds,
        ) as get_sounds,
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            return_value={"id": "s1"},
        ) as get_default,
    ):
        await entity.async_update()

    assert entity.options == ["One"]
    assert entity.current_option == "One"
    assert entity.available is True
    get_sounds.assert_awaited_once_with(login, "SOUND-SERIAL", "TYPE", "")
    get_default.assert_awaited_once_with(login, "SOUND-SERIAL", "TYPE")

    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_notification_sounds",
            new_callable=AsyncMock,
        ) as get_sounds_again,
        patch(
            "custom_components.alexa_media.select.AlexaAPI.get_default_notification_sound",
            new_callable=AsyncMock,
            return_value=None,
        ) as get_default_again,
    ):
        await entity.async_update()

    get_sounds_again.assert_not_awaited()
    get_default_again.assert_awaited_once_with(login, "SOUND-SERIAL", "TYPE")
    assert entity.current_option == "One"


@pytest.mark.asyncio
async def test_alarm_select_option_success_and_failure():
    """Selecting a sound updates the state; an API failure raises."""
    entity, _client, login, _hass = make_alarm_select()
    entity._sounds = {"s1": "One", "s2": "Two"}
    entity._sound_id = "s1"

    with patch(
        "custom_components.alexa_media.select.AlexaAPI.set_default_notification_sound",
        new_callable=AsyncMock,
        return_value=True,
    ) as set_sound:
        await entity.async_select_option("Two")

    set_sound.assert_awaited_once_with(login, "SOUND-SERIAL", "TYPE", "s2")
    assert entity.current_option == "Two"
    entity.async_write_ha_state.assert_called_once()

    entity.async_write_ha_state.reset_mock()
    with (
        patch(
            "custom_components.alexa_media.select.AlexaAPI.set_default_notification_sound",
            new_callable=AsyncMock,
            return_value=False,
        ) as set_failed,
        pytest.raises(HomeAssistantError, match="Kitchen Echo"),
    ):
        await entity.async_select_option("One")

    set_failed.assert_awaited_once_with(login, "SOUND-SERIAL", "TYPE", "s1")
    assert entity.current_option == "Two"
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_setup_clears_pending_marker_without_devices():
    """A successful empty select setup clears its pending refresh marker."""
    hass = MagicMock()
    login = MagicMock(email=EMAIL, url="amazon.com")
    runtime = install_account(
        hass,
        EMAIL,
        {
            **make_account(login),
            "dependent_platform_refresh_pending": {"select"},
        },
    )

    result = await async_setup_platform(
        hass, {CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}, MagicMock()
    )

    assert result is True
    assert runtime["dependent_platform_refresh_pending"] == set()
