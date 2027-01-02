"""Tests for the Alexa Account connected-device discovery switch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers.entity import EntityCategory
from integration_test_helpers import capture_setup
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media import switch as switch_platform
from custom_components.alexa_media.const import (
    CONF_EXTENDED_ENTITY_DISCOVERY,
    CONNECTED_DEVICES_RELOAD_FAILED,
    CONNECTED_DEVICES_RELOAD_PENDING,
    DEFAULT_EXTENDED_ENTITY_DISCOVERY,
    DOMAIN,
)
from custom_components.alexa_media.runtime_data import AlexaRuntimeData
from custom_components.alexa_media.switch import (
    AlexaAccountConnectedDevicesSwitch,
    async_refresh_switches,
    async_setup_entry,
    async_unload_entry,
)

EMAIL = "test@example.com"  # noqa: S105


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


def _entry(
    *,
    entry_id: str | None = "entry-one",
    data=None,
    options=None,
    runtime_data=None,
):
    return SimpleNamespace(
        entry_id=entry_id,
        data={"email": EMAIL, **(data or {})},
        options=dict(options or {}),
        runtime_data=runtime_data,
        async_on_unload=MagicMock(),
    )


def test_connected_devices_switch_metadata_and_applied_state():
    """The switch reports applied runtime state, not an unapplied saved option."""
    entry = _entry(
        data={CONF_EXTENDED_ENTITY_DISCOVERY: True},
        runtime_data={"options": {CONF_EXTENDED_ENTITY_DISCOVERY: True}},
    )
    entity = AlexaAccountConnectedDevicesSwitch(entry)

    assert entity.unique_id == "entry-one_connected_devices"
    assert entity.translation_key == "connected_devices"
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.icon == "mdi:devices"
    assert entity.should_poll is False
    assert entity.device_info["identifiers"] == {(DOMAIN, "account_entry-one")}
    assert entity.is_on is True

    entry.runtime_data = {"options": {CONF_EXTENDED_ENTITY_DISCOVERY: False}}
    assert entity.is_on is False

    # Missing runtime data cannot confirm the saved preference as applied.
    entry.runtime_data = None
    assert entity.is_on is DEFAULT_EXTENDED_ENTITY_DISCOVERY is False
    assert entity.extra_state_attributes == {"pending_state": "on"}

    entry.options = {CONF_EXTENDED_ENTITY_DISCOVERY: False}
    entry.data = {"email": EMAIL}
    assert entity.is_on is False
    assert entity.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_connected_devices_switch_persists_option_and_skips_noop():
    """Toggling stores options without touching data or unrelated options."""
    entry = _entry(
        data={CONF_EXTENDED_ENTITY_DISCOVERY: True},
        options={"queue_delay": 2.5},
        runtime_data={"options": {CONF_EXTENDED_ENTITY_DISCOVERY: True}},
    )
    hass = MagicMock()

    def update_entry(_entry, **kwargs):
        entry.options = dict(kwargs["options"])
        # A synchronous reload listener applies the new runtime option.
        entry.runtime_data["options"][CONF_EXTENDED_ENTITY_DISCOVERY] = entry.options[
            CONF_EXTENDED_ENTITY_DISCOVERY
        ]

    hass.config_entries.async_update_entry = MagicMock(side_effect=update_entry)
    entity = AlexaAccountConnectedDevicesSwitch(entry)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()

    await entity.async_turn_on()
    hass.config_entries.async_update_entry.assert_not_called()
    entity.async_write_ha_state.assert_not_called()

    await entity.async_turn_off()
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={
            "queue_delay": 2.5,
            CONF_EXTENDED_ENTITY_DISCOVERY: False,
        },
    )
    assert entry.data[CONF_EXTENDED_ENTITY_DISCOVERY] is True
    assert entity.is_on is False
    entity.async_write_ha_state.assert_called_once()

    hass.config_entries.async_update_entry.reset_mock()
    entity.async_write_ha_state.reset_mock()
    await entity.async_turn_off()
    hass.config_entries.async_update_entry.assert_not_called()
    entity.async_write_ha_state.assert_not_called()

    await entity.async_turn_on()
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={
            "queue_delay": 2.5,
            CONF_EXTENDED_ENTITY_DISCOVERY: True,
        },
    )
    assert entity.is_on is True
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_connected_devices_switch_writes_into_empty_options():
    """Enabling discovery from empty options writes only the discovery key."""
    entry = _entry(options={})
    hass = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    entity = AlexaAccountConnectedDevicesSwitch(entry)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()

    await entity.async_turn_on()

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={CONF_EXTENDED_ENTITY_DISCOVERY: True},
    )
    assert entry.data == {"email": EMAIL}
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_connected_devices_switch_updates_state_and_reloads(hass):
    """A platform entity toggles the option and reaches the update listener."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": EMAIL, "url": "amazon.com"},
        options={"queue_delay": 2.0},
    )
    entry.add_to_hass(hass)
    account = AlexaRuntimeData(config_entry=entry)
    account["notifications"] = {}
    entry.runtime_data = account
    entry.add_update_listener(alexa_media.update_listener)

    platform = MockEntityPlatform(
        hass, domain="switch", platform_name=DOMAIN, platform=switch_platform
    )
    reload = AsyncMock(return_value=True)
    with (
        patch.object(
            switch_platform, "async_setup_platform", AsyncMock(return_value=True)
        ),
        patch.object(hass.config_entries, "async_reload", reload),
    ):
        assert await platform.async_setup_entry(entry)
        await hass.async_block_till_done()

        entity = next(
            entity
            for entity in platform.entities.values()
            if entity.unique_id == f"{entry.entry_id}_connected_devices"
        )
        assert hass.states.get(entity.entity_id).state == "off"
        assert entry.options == {"queue_delay": 2.0}

        await entity.async_turn_on()
        await hass.async_block_till_done()
        assert hass.states.get(entity.entity_id).state == "on"
        assert entry.options[CONF_EXTENDED_ENTITY_DISCOVERY] is True
        assert entry.options["queue_delay"] == 2.0
        assert account.options[CONF_EXTENDED_ENTITY_DISCOVERY] is True
        reload.assert_awaited_once_with(entry.entry_id)

        reload.reset_mock()
        await entity.async_turn_off()
        await hass.async_block_till_done()
        assert hass.states.get(entity.entity_id).state == "off"
        assert entry.options[CONF_EXTENDED_ENTITY_DISCOVERY] is False
        assert account.options[CONF_EXTENDED_ENTITY_DISCOVERY] is False
        reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_connected_devices_switch_reports_pending_and_failed_application():
    """The entity reports applied state with pending/failed metadata."""
    entry = SimpleNamespace(
        entry_id="entry-one",
        data={"email": EMAIL},
        options={CONF_EXTENDED_ENTITY_DISCOVERY: False},
        runtime_data={
            "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
            CONNECTED_DEVICES_RELOAD_PENDING: True,
            CONNECTED_DEVICES_RELOAD_FAILED: True,
        },
    )
    entity = AlexaAccountConnectedDevicesSwitch(entry)

    assert entity.is_on is True
    assert entity.extra_state_attributes == {
        "pending_state": "off",
        "reload_failed": True,
    }

    # A later retry is pending but has not failed yet.
    entry.runtime_data.pop(CONNECTED_DEVICES_RELOAD_FAILED)
    assert entity.extra_state_attributes == {"pending_state": "off"}

    # Reverting the saved value to the applied value clears pending metadata.
    entry.options = {CONF_EXTENDED_ENTITY_DISCOVERY: True}
    assert entity.is_on is True
    assert entity.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_connected_devices_switch_retries_saved_value_after_failure():
    """Repeating the same target retries a reload instead of becoming a no-op."""
    entry = SimpleNamespace(
        entry_id="entry-one",
        data={"email": EMAIL},
        options={CONF_EXTENDED_ENTITY_DISCOVERY: False},
        runtime_data={"options": {CONF_EXTENDED_ENTITY_DISCOVERY: True}},
    )
    hass = MagicMock()
    entity = AlexaAccountConnectedDevicesSwitch(entry)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()

    with patch.object(alexa_media, "update_listener", AsyncMock()) as update_listener:
        await entity.async_turn_off()

    hass.config_entries.async_update_entry.assert_not_called()
    update_listener.assert_awaited_once_with(hass, entry)


@pytest.mark.asyncio
async def test_connected_devices_switch_reload_failure_retries_same_target(hass):
    """A failed reload keeps the applied state and a repeated off retries it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": EMAIL, "url": "amazon.com"},
        options={
            CONF_EXTENDED_ENTITY_DISCOVERY: True,
            "queue_delay": 2.0,
        },
    )
    entry.add_to_hass(hass)
    account = AlexaRuntimeData(config_entry=entry)
    account["notifications"] = {}
    entry.runtime_data = account
    entry.add_update_listener(alexa_media.update_listener)

    platform = MockEntityPlatform(
        hass, domain="switch", platform_name=DOMAIN, platform=switch_platform
    )
    reload = AsyncMock(return_value=False)
    with (
        patch.object(
            switch_platform, "async_setup_platform", AsyncMock(return_value=True)
        ),
        patch.object(hass.config_entries, "async_reload", reload),
    ):
        assert await platform.async_setup_entry(entry)
        await hass.async_block_till_done()
        entity = next(
            entity
            for entity in platform.entities.values()
            if entity.unique_id == f"{entry.entry_id}_connected_devices"
        )
        assert hass.states.get(entity.entity_id).state == "on"

        await entity.async_turn_off()
        await hass.async_block_till_done()

        assert entry.options[CONF_EXTENDED_ENTITY_DISCOVERY] is False
        assert account["options"][CONF_EXTENDED_ENTITY_DISCOVERY] is True
        state = hass.states.get(entity.entity_id)
        assert state.state == "on"
        assert state.attributes["pending_state"] == "off"
        assert state.attributes["reload_failed"] is True
        reload.assert_awaited_once_with(entry.entry_id)

        reload.return_value = True
        await entity.async_turn_off()
        await hass.async_block_till_done()

        assert reload.await_count == 2
        assert account["options"][CONF_EXTENDED_ENTITY_DISCOVERY] is False
        state = hass.states.get(entity.entity_id)
        assert state.state == "off"
        assert "pending_state" not in state.attributes
        assert "reload_failed" not in state.attributes


@pytest.mark.asyncio
async def test_refresh_switch_helper_requires_adder_and_cleans_config():
    """The refresh helper skips a missing adder and strips credentials."""
    hass = MagicMock()
    assert await async_refresh_switches(hass, {"email": EMAIL}, {}) is False

    account = {"switch_add_devices": MagicMock()}
    config = {
        "email": EMAIL,
        "password": "secret",  # noqa: S105  # nosec B105
        "otp_secret": "OTP",  # noqa: S105  # nosec B105
        "oauth": {"access_token": "token"},  # noqa: S105  # nosec B105
        "url": "amazon.com",
    }
    with patch.object(
        switch_platform, "async_setup_platform", AsyncMock(return_value=True)
    ) as setup:
        assert await async_refresh_switches(hass, config, account) is True

    passed = setup.await_args.args[1]
    assert passed["email"] == EMAIL
    assert not ({"password", "otp_secret", "oauth"} & set(passed))
    assert config["password"] == "secret"


@pytest.mark.asyncio
async def test_switch_setup_entry_adds_account_switch_once():
    """The account switch is submitted once per account setup."""
    entry = _entry()
    account = {"entities": {"media_player": {}, "switch": {}}, "notifications": {}}
    add_devices = MagicMock()
    with (
        patch.object(
            switch_platform, "async_setup_platform", AsyncMock(return_value=True)
        ),
        patch.object(
            switch_platform,
            "get_account_for_entry_or_email",
            return_value=account,
        ),
        patch.object(switch_platform, "async_dispatcher_connect", MagicMock()),
    ):
        assert await async_setup_entry(MagicMock(), entry, add_devices)
        assert await async_setup_entry(MagicMock(), entry, add_devices)

    add_devices.assert_called_once()
    assert isinstance(
        add_devices.call_args.args[0][0], AlexaAccountConnectedDevicesSwitch
    )
    assert isinstance(
        account["account_connected_devices_switch"],
        AlexaAccountConnectedDevicesSwitch,
    )
    assert account["account_switch_forwarded"] is True
    assert account["switch_add_devices"] is add_devices


def _runtime_account(entry, *, with_plug=True):
    """Build runtime account data that the switch platform can discover."""
    account = AlexaRuntimeData(config_entry=entry)
    account["notifications"] = {}
    account["login_obj"] = SimpleNamespace(email=EMAIL, url="amazon.com")
    account["coordinator"] = MagicMock()
    account["coordinator"].data = {}
    account["coordinator"].last_update_success = True
    if with_plug:
        account["devices"]["smart_switch"] = [
            {"id": "plug-1", "name": "Coffee Maker", "is_hue_v1": False}
        ]
    return account


@pytest.mark.asyncio
async def test_connected_devices_switch_reload_removes_and_restores_entities(hass):
    """Toggling off removes extended entities on reload; toggling on restores them."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": EMAIL, "url": "amazon.com"},
        options={
            CONF_EXTENDED_ENTITY_DISCOVERY: True,
            "queue_delay": 1.5,
        },
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _runtime_account(entry)
    entry.add_update_listener(alexa_media.update_listener)
    platforms = []
    kids = SimpleNamespace(
        track=MagicMock(),
        async_add_when_dashboard=AsyncMock(),
        async_start=AsyncMock(),
    )

    async def reload_entry(entry_id):
        nonlocal platform
        assert entry_id == entry.entry_id
        await platforms[-1].async_reset()
        entry.runtime_data = _runtime_account(entry)
        platform = MockEntityPlatform(
            hass, domain="switch", platform_name=DOMAIN, platform=switch_platform
        )
        platforms.append(platform)
        assert await platform.async_setup_entry(entry)
        return True

    reload = AsyncMock(side_effect=reload_entry)
    with (
        patch.object(switch_platform, "async_get_state", return_value=kids),
        patch.object(hass.config_entries, "async_reload", reload),
    ):
        platform = MockEntityPlatform(
            hass, domain="switch", platform_name=DOMAIN, platform=switch_platform
        )
        platforms.append(platform)
        assert await platform.async_setup_entry(entry)
        await hass.async_block_till_done()
        account_switch_id = f"{entry.entry_id}_connected_devices"
        assert {entity.unique_id for entity in platform.entities.values()} == {
            "plug-1",
            account_switch_id,
        }
        plug_entity_id = next(
            entity.entity_id
            for entity in platform.entities.values()
            if entity.unique_id == "plug-1"
        )
        account_switch = next(
            entity
            for entity in platform.entities.values()
            if entity.unique_id == account_switch_id
        )
        assert hass.states.get(account_switch.entity_id).state == "on"

        await account_switch.async_turn_off()
        await hass.async_block_till_done()
        assert entry.options[CONF_EXTENDED_ENTITY_DISCOVERY] is False
        assert entry.options["queue_delay"] == 1.5
        old_plug_state = hass.states.get(plug_entity_id)
        assert old_plug_state is None or old_plug_state.state == "unavailable"
        assert {entity.unique_id for entity in platform.entities.values()} == {
            account_switch_id,
        }
        account_switch = next(
            entity
            for entity in platform.entities.values()
            if entity.unique_id == account_switch_id
        )
        assert hass.states.get(account_switch.entity_id).state == "off"

        await account_switch.async_turn_on()
        await hass.async_block_till_done()
        assert entry.options[CONF_EXTENDED_ENTITY_DISCOVERY] is True
        assert {entity.unique_id for entity in platform.entities.values()} == {
            "plug-1",
            account_switch_id,
        }
        account_switch = next(
            entity
            for entity in platform.entities.values()
            if entity.unique_id == account_switch_id
        )
        assert hass.states.get(account_switch.entity_id).state == "on"


@pytest.mark.asyncio
async def test_switch_setup_entry_does_not_add_account_switch_on_failure():
    """A platform setup failure propagates before adding the account switch."""
    entry = _entry()
    account = {"entities": {"media_player": {}, "switch": {}}}
    add_devices = MagicMock()
    with (
        patch.object(
            switch_platform, "async_setup_platform", AsyncMock(return_value=False)
        ),
        patch.object(
            switch_platform,
            "get_account_for_entry_or_email",
            return_value=account,
        ),
    ):
        with pytest.raises(PlatformNotReady):
            await async_setup_entry(MagicMock(), entry, add_devices)

    add_devices.assert_not_called()
    assert "account_connected_devices_switch" not in account
    assert "account_switch_forwarded" not in account


@pytest.mark.asyncio
@pytest.mark.parametrize("has_hass", [True, False])
async def test_switch_unload_removes_only_started_account_switch(has_hass):
    """Unload skips a switch whose add was aborted before hass was assigned."""
    account_switch = MagicMock(async_remove=AsyncMock())
    if not has_hass:
        account_switch.hass = None
    account = {
        "entities": {
            "switch": {},
            "amazon_kids_switch": [],
        },
        "account_connected_devices_switch": account_switch,
    }
    entry = MagicMock()
    with patch.object(
        switch_platform,
        "get_account_for_entry_or_email",
        return_value=account,
    ):
        assert await async_unload_entry(MagicMock(), entry)

    if has_hass:
        account_switch.async_remove.assert_awaited_once()
    else:
        account_switch.async_remove.assert_not_awaited()
    assert "account_connected_devices_switch" not in account


@pytest.mark.asyncio
async def test_setup_alexa_forwards_account_switch_without_echoes(hass):
    """The account switch platform is forwarded even without Echo devices."""
    captured = await capture_setup(hass)

    forwarded = [call.args[1] for call in captured.forward_entry_setups.await_args_list]
    assert ["switch"] in forwarded
    assert ["sensor"] in forwarded
    assert ["light"] in forwarded
    assert ["binary_sensor"] in forwarded
    await captured.close()


@pytest.mark.asyncio
async def test_setup_alexa_skips_forwarded_account_platforms(hass):
    """Platforms already forwarded by media-player setup are not loaded twice."""
    captured = await capture_setup(
        hass,
        account_values={
            "account_switch_forwarded": True,
            "account_light_forwarded": True,
            "account_binary_sensor_forwarded": True,
        },
    )

    forwarded = [call.args[1] for call in captured.forward_entry_setups.await_args_list]
    assert ["switch"] not in forwarded
    assert ["light"] not in forwarded
    assert ["binary_sensor"] not in forwarded
    await captured.close()
