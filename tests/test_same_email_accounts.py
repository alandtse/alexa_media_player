"""Two entries sharing one email on different Amazon sites stay separate."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_URL
import pytest
from runtime_test_helpers import install_account, remove_account
from test_runtime_data import _entry, auto_enable_custom_integrations, fake_login

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media import (
    alarm_control_panel,
    binary_sensor,
    button,
    select,
    sensor,
    switch,
)
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.helpers import get_account, hide_email
from custom_components.alexa_media.notify import AlexaNotificationService

__all__ = ["auto_enable_custom_integrations", "fake_login"]

EMAIL = "test@example.com"
SITES = ("amazon.com", "amazon.co.uk")


class _Looked(Exception):
    """Stop a platform setup once it has resolved its account."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform", [alarm_control_panel, binary_sensor, button, select, sensor, switch]
)
@pytest.mark.parametrize("site", SITES)
async def test_discovery_resolves_the_account_for_its_site(
    platform, site, monkeypatch
) -> None:
    """Discovery passes the site in its payload, not in the platform config."""
    hass = MagicMock()
    accounts = {
        url: install_account(hass, EMAIL, {"login_obj": MagicMock(url=url)}, url=url)
        for url in SITES
    }
    found = []

    def _lookup(*args):
        found.append(get_account(*args))
        raise _Looked

    monkeypatch.setattr(platform, "get_account", _lookup)

    with pytest.raises(_Looked):
        await platform.async_setup_platform(
            hass,
            {},
            MagicMock(),
            {"config": {CONF_EMAIL: EMAIL, CONF_URL: site}},
        )

    assert found == [accounts[site]]


async def _setup_both(hass, fake_login):
    """Set up one entry per site for the same email."""
    entries = []
    for site in SITES:
        entry = _entry(EMAIL, site)
        entry.add_to_hass(hass)
        entries.append(entry)
    for entry in entries:
        if entry.state is not ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event", ["alexa_media_relogin_required", "alexa_media_relogin_success"]
)
async def test_relogin_events_only_reach_their_site(hass, fake_login, event) -> None:
    """A relogin event for one site leaves the other entry alone."""
    us, uk = await _setup_both(hass, fake_login)
    setup = alexa_media.setup_alexa
    setup.reset_mock()

    hass.bus.async_fire(event, {"email": hide_email(EMAIL), "url": "amazon.co.uk"})
    await hass.async_block_till_done()

    assert [call.args[1] for call in setup.await_args_list] == [uk]
    assert us.runtime_data["login_obj"].reset.await_count == 0


@pytest.mark.asyncio
async def test_removing_one_site_keeps_the_others_recovery(hass, fake_login) -> None:
    """Removal drops neither the sibling's listeners nor the shared cookie."""
    us, uk = await _setup_both(hass, fake_login)
    with patch.object(alexa_media, "AlexaLogin") as cleanup_login:
        assert await hass.config_entries.async_remove(us.entry_id)
        await hass.async_block_till_done()

    cleanup_login.assert_not_called()

    setup = alexa_media.setup_alexa
    setup.reset_mock()
    hass.bus.async_fire(
        "alexa_media_relogin_required",
        {"email": hide_email(EMAIL), "url": "amazon.co.uk"},
    )
    await hass.async_block_till_done()

    assert [call.args[1] for call in setup.await_args_list] == [uk]


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_device_fallback_does_not_cross_sites(shared, monkeypatch) -> None:
    """With a shared email, another entry's cached device list is discarded."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    for url in SITES if shared else SITES[:1]:
        install_account(hass, EMAIL, {}, url=url)
    cache = {EMAIL: ["sibling device"]}
    seen = []

    async def _get_devices(login):
        seen.append(cache.get(login.email))
        return []

    monkeypatch.setattr(alexa_media.AlexaAPI, "devices", cache)
    monkeypatch.setattr(alexa_media.AlexaAPI, "get_devices", _get_devices)

    await alexa_media._async_get_devices(hass, MagicMock(email=EMAIL))

    assert seen == [None if shared else ["sibling device"]]


@pytest.mark.asyncio
async def test_announcement_stays_on_the_targeted_account() -> None:
    """The same serial on another site is not announced to."""
    service = object.__new__(AlexaNotificationService)
    service.hass = MagicMock()
    service.hass.states.get.return_value = None
    players = []
    for url, entity_id in zip(SITES, ("media_player.us", "media_player.uk")):
        player = MagicMock(
            entity_id=entity_id,
            device_serial_number="SERIAL",
            available=True,
            cluster_members=[],
        )
        player.async_send_announcement = AsyncMock()
        players.append(player)
        install_account(
            service.hass,
            EMAIL,
            {"entities": {"media_player": {"SERIAL": player}}, "options": {}},
            url=url,
        )

    await service.async_send_message(
        "hello", target=["media_player.us"], data={"type": "announce"}
    )

    players[0].async_send_announcement.assert_awaited_once()
    players[1].async_send_announcement.assert_not_awaited()


@pytest.mark.parametrize("site", SITES)
def test_dnd_update_only_reaches_its_site(site) -> None:
    """The same serial on another site keeps its own DND state."""
    switch_entity = object.__new__(switch.DNDSwitch)
    switch_entity._client = MagicMock(
        device_serial_number="SERIAL", dnd_state=False, **{"_login.url": SITES[0]}
    )
    switch_entity._switch_property = "dnd_state"
    switch_entity.schedule_update_ha_state = MagicMock()
    with (
        patch.object(switch.DNDSwitch, "enabled", True, create=True),
        patch.object(switch.DNDSwitch, "is_on", False, create=True),
    ):
        switch_entity._handle_event(
            {
                "dnd_update": [{"deviceSerialNumber": "SERIAL", "enabled": True}],
                "url": site,
            }
        )

    assert switch_entity._client.dnd_state is (site == SITES[0])


def _active_login(url):
    login = MagicMock(email=EMAIL, url=url, close_requested=False)
    login.session.closed = False
    login.status = {"login_successful": True}
    return login


@pytest.mark.asyncio
async def test_global_last_called_update_does_not_use_a_sibling() -> None:
    """A refresh of a removed entry is not stored on the other marketplace (#3824)."""
    hass = MagicMock()
    us_login = _active_login("amazon.com")
    install_account(hass, EMAIL, {"login_obj": us_login}, url="amazon.com")
    uk = install_account(
        hass, EMAIL, {"login_obj": _active_login("amazon.co.uk")}, url="amazon.co.uk"
    )
    remove_account(hass, EMAIL, "amazon.com")

    last_called = {"summary": "hello", "timestamp": 1, "serialNumber": "SERIAL"}
    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(return_value=last_called),
        ),
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(hass, us_login, EMAIL)

    assert uk.get("last_called") is None
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_global_last_called_update_discards_a_replaced_runtime() -> None:
    """A runtime detached during the read does not receive the result (#3824)."""
    hass = MagicMock()
    us_login = _active_login("amazon.com")
    us = install_account(hass, EMAIL, {"login_obj": us_login}, url="amazon.com")
    last_called = {"summary": "hello", "timestamp": 1, "serialNumber": "SERIAL"}

    async def _read(_login):
        # The entry is unloaded or replaced while the history read is in flight.
        us.config_entry.runtime_data = None
        return last_called

    with (
        patch.object(
            alexa_media.AlexaAPI,
            "get_last_device_serial",
            AsyncMock(side_effect=_read),
        ),
        patch.object(alexa_media, "async_dispatcher_send") as dispatch,
    ):
        await alexa_media._async_update_last_called_global(hass, us_login, EMAIL)

    assert us.get("last_called") is None
    dispatch.assert_not_called()
