"""Runtime-data lifecycle tests for the Alexa Media Player integration."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexapyConnectionError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_URL
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from runtime_test_helpers import install_account, remove_account

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media.const import (
    ATTR_EMAIL,
    CONF_QUEUE_DELAY,
    DATA_ALEXAMEDIA,
    DOMAIN,
)
from custom_components.alexa_media.helpers import (
    get_account,
    get_account_for_entry,
    get_account_or_none,
)
from custom_components.alexa_media.runtime_data import AlexaRuntimeData
from custom_components.alexa_media.services import AlexaMediaServices

EMAIL = "test@example.com"
OTHER_EMAIL = "other@example.com"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


class FakeAlexaLogin:
    """Network-free stand-in for ``alexapy.AlexaLogin``."""

    instances: dict[str, FakeAlexaLogin] = {}
    raise_on_login = False

    def __init__(self, url, email, **kwargs):
        FakeAlexaLogin.instances[email] = self
        self.url = url
        self.email = email
        self.status = {}
        self.stats = {"login_timestamp": datetime(1, 1, 1), "api_calls": 0}
        self.session = MagicMock(closed=False)
        self.close = AsyncMock()
        self.save_cookiefile = AsyncMock()
        self.reset = AsyncMock()
        self.load_cookie = AsyncMock(return_value=None)

    async def login(self, cookies=None, **kwargs):
        """Succeed, or fail like an unreachable Amazon endpoint."""
        if FakeAlexaLogin.raise_on_login:
            raise AlexapyConnectionError("temporary")
        self.status["login_successful"] = True


@pytest.fixture
def fake_login():
    """Patch the Amazon login layer and the platform fan-out."""
    FakeAlexaLogin.instances = {}
    FakeAlexaLogin.raise_on_login = False
    with (
        patch("custom_components.alexa_media.AlexaLogin", FakeAlexaLogin),
        patch("custom_components.alexa_media.LOGIN_MAX_WAIT_S", 0.01),
        patch(
            "custom_components.alexa_media.setup_alexa",
            AsyncMock(return_value=True),
        ),
    ):
        yield FakeAlexaLogin


def _entry(email: str = EMAIL, url: str = "amazon.com") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: email,
            CONF_PASSWORD: "password",
            CONF_URL: url,
        },
    )


async def _setup(hass, entry, fake_login) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_stores_runtime_data_on_the_entry(hass, fake_login):
    """Setup creates typed runtime data and leaves no per-entry hass.data."""
    entry = _entry()
    await _setup(hass, entry, fake_login)

    assert entry.state is ConfigEntryState.LOADED
    runtime = entry.runtime_data
    assert isinstance(runtime, AlexaRuntimeData)
    assert runtime["config_entry"] is entry
    assert runtime["login_obj"] is FakeAlexaLogin.instances[EMAIL]
    assert runtime["options"][CONF_QUEUE_DELAY] == 1.5
    assert isinstance(runtime["devices"], dict)
    assert "accounts" not in hass.data.get(DATA_ALEXAMEDIA, {})
    assert get_account(hass, EMAIL) is runtime
    assert get_account_or_none(hass, "missing@example.com") is None


async def test_same_email_accounts_resolve_by_url(hass):
    """Two marketplaces for one email keep separate runtime records."""
    first = _entry(EMAIL, "amazon.com")
    second = _entry(EMAIL, "amazon.co.uk")
    first.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.com"), config_entry=first
    )
    second.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.co.uk"), config_entry=second
    )
    first.add_to_hass(hass)
    second.add_to_hass(hass)

    assert get_account(hass, EMAIL, "amazon.com") is first.runtime_data
    assert get_account(hass, EMAIL, "amazon.co.uk") is second.runtime_data
    with pytest.raises(KeyError):
        get_account(hass, EMAIL)
    assert get_account_for_entry(first) is first.runtime_data
    assert get_account_for_entry(second) is second.runtime_data


async def test_two_entries_do_not_share_runtime_state(hass, fake_login):
    """Each config entry owns an independent runtime record."""
    first = _entry(EMAIL)
    second = _entry(OTHER_EMAIL)
    await _setup(hass, first, fake_login)
    await _setup(hass, second, fake_login)

    first_runtime = first.runtime_data
    second_runtime = second.runtime_data
    assert first_runtime is not second_runtime
    assert first_runtime["devices"] is not second_runtime["devices"]
    assert first_runtime["entities"] is not second_runtime["entities"]

    first_runtime["entities"]["media_player"]["serial-a"] = object()
    assert "serial-a" not in second_runtime["entities"]["media_player"]
    assert get_account(hass, EMAIL) is first_runtime
    assert get_account(hass, OTHER_EMAIL) is second_runtime


async def test_reload_replaces_runtime_data(hass, fake_login):
    """Home Assistant deletes runtime data on unload; reload builds a new record."""
    entry = _entry()
    await _setup(hass, entry, fake_login)
    first_runtime = entry.runtime_data

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not first_runtime
    assert isinstance(entry.runtime_data, AlexaRuntimeData)
    # The display reload budget is the one value that must outlive a reload.
    from custom_components.alexa_media.display import _DISPLAY_RELOAD_BUDGET

    _DISPLAY_RELOAD_BUDGET[entry.entry_id] = 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _DISPLAY_RELOAD_BUDGET[entry.entry_id] == 1
    _DISPLAY_RELOAD_BUDGET.clear()


async def test_unload_cancels_every_owned_resource(hass, fake_login):
    """Unload stops timers, tasks and listeners without destroying reload state."""
    entry = _entry()
    await _setup(hass, entry, fake_login)
    runtime = entry.runtime_data

    async def _sleep_forever():
        await asyncio.sleep(3600)

    notifications_task = hass.async_create_task(_sleep_forever())
    last_called_task = hass.async_create_task(_sleep_forever())
    runtime["notifications_refresh_task"] = notifications_task
    runtime["last_called_probe_task"] = last_called_task

    debouncer = MagicMock()
    runtime["confirm_refresh_debouncer"] = debouncer
    kids = MagicMock()
    runtime["amazon_kids"] = kids
    relogin_unsub = MagicMock()
    runtime["relogin_unsubs"] = (relogin_unsub,)
    display_state = MagicMock()
    runtime["display_states"] = {"SERIAL": display_state}
    reload_unsub = MagicMock()
    runtime["display_reload_unsub"] = reload_unsub

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert notifications_task.cancelled()
    assert last_called_task.cancelled()
    debouncer.async_cancel.assert_called_once()
    kids.async_stop.assert_called_once()
    relogin_unsub.assert_called_once()
    display_state.async_stop.assert_called_once()
    reload_unsub.assert_called_once()
    assert "relogin_unsubs" not in runtime
    # Home Assistant detached the record; the captured object has no live work.
    assert getattr(entry, "runtime_data", None) is None
    assert runtime.get("notifications_refresh_task") is None


async def test_unload_uses_the_runtime_record_when_the_email_changed(hass):
    """A reauth that edited the entry email must still drop old listeners."""
    entry = _entry("new@example.com")
    login = MagicMock(email="old@example.com")
    login.session = MagicMock(closed=False)
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    runtime = AlexaRuntimeData(login_obj=login, config_entry=entry)
    unsub = MagicMock()
    runtime["relogin_unsubs"] = (unsub,)
    entry.runtime_data = runtime
    entry.add_to_hass(hass)

    with patch("custom_components.alexa_media.ALEXA_COMPONENTS", []):
        assert await alexa_media.async_unload_entry(hass, entry)

    unsub.assert_called_once()
    login.close.assert_awaited_once()


def test_removal_clears_display_caches_without_runtime_data():
    """Permanent removal releases cross-reload display state after unload."""
    from custom_components.alexa_media.display import (
        _DISPLAY_PENDING,
        _DISPLAY_RELOAD_BUDGET,
    )

    entry = _entry()
    _DISPLAY_PENDING[entry.entry_id] = {"SERIAL"}
    _DISPLAY_RELOAD_BUDGET[entry.entry_id] = 1

    alexa_media._stop_display_recovery(MagicMock(), EMAIL, entry, clear_caches=True)

    assert entry.entry_id not in _DISPLAY_PENDING
    assert entry.entry_id not in _DISPLAY_RELOAD_BUDGET


async def test_unload_keeps_metrics_while_another_entry_sets_up(hass):
    """A second account still setting up keeps the per-run collector alive."""
    first = _entry()
    second = _entry(OTHER_EMAIL)
    first.runtime_data = AlexaRuntimeData(config_entry=first)
    second.runtime_data = AlexaRuntimeData(config_entry=second)
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    second.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    hass.data = {
        DATA_ALEXAMEDIA: {
            "metrics": MagicMock(),
            "notify_service": MagicMock(),
        }
    }

    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections",
            new_callable=AsyncMock,
        ),
    ):
        assert await alexa_media.async_unload_entry(hass, first)

    assert "metrics" in hass.data[DATA_ALEXAMEDIA]
    assert "notify_service" in hass.data[DATA_ALEXAMEDIA]


async def test_remove_entry_clears_runtime_data(hass, fake_login):
    """Removing an entry detaches and closes its runtime record."""
    entry = _entry()
    await _setup(hass, entry, fake_login)
    runtime = entry.runtime_data
    login = runtime["login_obj"]

    with patch(
        "custom_components.alexa_media.AlexaLogin",
        MagicMock(return_value=MagicMock(delete_cookiefile=AsyncMock())),
    ):
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    assert getattr(entry, "runtime_data", None) is None
    login.close.assert_awaited()


async def test_setup_retry_reuses_runtime_data_and_refreshes_options(hass, fake_login):
    """A ConfigEntryNotReady retry keeps the record but reloads effective options."""
    entry = _entry()
    entry.add_to_hass(hass)
    runtime = AlexaRuntimeData(config_entry=entry)
    entry.runtime_data = runtime

    FakeAlexaLogin.raise_on_login = True
    with pytest.raises(alexa_media.ConfigEntryNotReady):
        await alexa_media.async_setup_entry(hass, entry)
    FakeAlexaLogin.raise_on_login = False

    assert entry.runtime_data is runtime

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_QUEUE_DELAY: 3.0}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.runtime_data is runtime
    assert runtime["options"][CONF_QUEUE_DELAY] == 3.0


async def test_services_reject_ambiguous_smart_home_email(hass):
    """Smart-home calls never guess between two entries that share an email."""
    first = _entry(EMAIL, "amazon.com")
    second = _entry(EMAIL, "amazon.co.uk")
    first.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.com"), config_entry=first
    )
    second.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.co.uk"), config_entry=second
    )
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    first.mock_state(hass, ConfigEntryState.LOADED)
    second.mock_state(hass, ConfigEntryState.LOADED)

    services = AlexaMediaServices(hass)
    accounts = services._get_accounts()
    # Shared handlers can act on every matching account without guessing.
    services._validate_requested_emails([EMAIL], accounts)
    with pytest.raises(ServiceValidationError, match="Multiple Alexa accounts use"):
        await services._smart_home_account(
            MagicMock(context=MagicMock(user_id=None), data={ATTR_EMAIL: EMAIL})
        )


async def test_requested_duplicate_email_acts_on_every_marketplace(hass):
    """A targeted force_logout reaches both entries that share the email."""
    accounts = []
    for url in ("amazon.com", "amazon.co.uk"):
        entry = _entry(EMAIL, url)
        entry.runtime_data = AlexaRuntimeData(
            login_obj=MagicMock(email=EMAIL, url=url), config_entry=entry
        )
        entry.runtime_data["relogin_unsubs"] = (MagicMock(),)
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        accounts.append(entry.runtime_data)

    services = AlexaMediaServices(hass)
    with patch(
        "custom_components.alexa_media.services.report_relogin_required",
        return_value=True,
    ) as report:
        assert await services.force_logout(MagicMock(data={ATTR_EMAIL: [EMAIL]}))

    assert report.call_count == 2
    assert {call.args[1] for call in report.call_args_list} == {
        account["login_obj"] for account in accounts
    }


async def test_unrelated_duplicate_email_does_not_block_a_service(hass):
    """Two entries sharing an email must not block a different account."""
    target = _entry(EMAIL, "amazon.com")
    target.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.com"), config_entry=target
    )
    target.add_to_hass(hass)
    target.mock_state(hass, ConfigEntryState.LOADED)
    for url in ("amazon.co.uk", "amazon.de"):
        duplicate = _entry(OTHER_EMAIL, url)
        duplicate.runtime_data = AlexaRuntimeData(
            login_obj=MagicMock(email=OTHER_EMAIL, url=url), config_entry=duplicate
        )
        duplicate.add_to_hass(hass)
        duplicate.mock_state(hass, ConfigEntryState.LOADED)

    updated = []

    async def update_last_called(login):
        updated.append(login)

    services = AlexaMediaServices(
        hass, functions={"update_last_called": update_last_called}
    )
    await services.last_call_handler(MagicMock(data={ATTR_EMAIL: [EMAIL]}))
    await hass.async_block_till_done()

    assert updated == [target.runtime_data["login_obj"]]


async def test_entity_target_survives_unrelated_duplicate_emails(hass):
    """An entity on one account resolves while other entries share an email."""
    serial = "G090LF1234567890"
    target = _entry(EMAIL, "amazon.com")
    target.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.com"), config_entry=target
    )
    target.runtime_data["entities"]["media_player"][serial] = MagicMock(
        unique_id=serial
    )
    target.runtime_data["devices"]["media_player"][serial] = {"deviceType": "ECHO"}
    target.add_to_hass(hass)
    target.mock_state(hass, ConfigEntryState.LOADED)
    for url in ("amazon.co.uk", "amazon.de"):
        duplicate = _entry(OTHER_EMAIL, url)
        duplicate.runtime_data = AlexaRuntimeData(
            login_obj=MagicMock(email=OTHER_EMAIL, url=url), config_entry=duplicate
        )
        duplicate.add_to_hass(hass)
        duplicate.mock_state(hass, ConfigEntryState.LOADED)

    services = AlexaMediaServices(hass)
    registry = MagicMock()
    registry.async_get.return_value = MagicMock(platform=DOMAIN, unique_id=serial)
    with patch(
        "custom_components.alexa_media.services.er.async_get",
        return_value=registry,
    ):
        login, resolved, device_type = services._resolve_device("media_player.kitchen")

    assert login is target.runtime_data["login_obj"]
    assert resolved == serial
    assert device_type == "ECHO"


async def test_cached_music_assets_use_the_marketplace(hass):
    """A resolved login reads the notifications of its own marketplace."""
    asset_id = "00000000-0000-4000-8000-000000000001"
    first = _entry(EMAIL, "amazon.com")
    first.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.com"), config_entry=first
    )
    first.runtime_data["notifications"] = {
        "S1": {
            "Alarm": {
                "a": {
                    "provider": "Amazon Music",
                    "musicEntity": "US track",
                    "musicAlarmId": asset_id,
                }
            }
        }
    }
    second = _entry(EMAIL, "amazon.co.uk")
    second.runtime_data = AlexaRuntimeData(
        login_obj=MagicMock(email=EMAIL, url="amazon.co.uk"), config_entry=second
    )
    second.runtime_data["notifications"] = {
        "S2": {
            "Alarm": {
                "b": {
                    "provider": "Spotify",
                    "musicEntity": "UK track",
                    "musicAlarmId": asset_id,
                }
            }
        }
    }
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    first.mock_state(hass, ConfigEntryState.LOADED)
    second.mock_state(hass, ConfigEntryState.LOADED)

    services = AlexaMediaServices(hass)
    assets = services._cached_music_assets(second.runtime_data["login_obj"])

    assert assets == {services._music_key("Spotify", "UK track"): asset_id}


async def test_media_teardown_uses_the_owning_entry(hass):
    """Teardown removes its coordinator listener after a reauth email change."""
    from custom_components.alexa_media.media_player import AlexaClient

    entry = _entry("new@example.com", "amazon.com")
    new_login = MagicMock(email="new@example.com", url="amazon.com")
    new_login.save_cookiefile = AsyncMock()
    new_login.close = AsyncMock()
    entry.runtime_data = AlexaRuntimeData(login_obj=new_login, config_entry=entry)
    coordinator = MagicMock()
    entry.runtime_data["coordinator"] = coordinator
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)

    entity = object.__new__(AlexaClient)
    entity.hass = hass
    entity._login = MagicMock(email="old@example.com", url="amazon.com")
    entity._listener = MagicMock()
    coordinator_unsub = MagicMock()
    entity._coordinator_unsub = coordinator_unsub
    entity.platform = SimpleNamespace(config_entry=entry)
    entity.update = MagicMock()

    await entity.async_will_remove_from_hass()

    entity._listener.assert_called_once()
    coordinator_unsub.assert_called_once_with()
    coordinator.async_remove_listener.assert_not_called()


async def test_services_only_expose_loaded_runtime_data(hass, fake_login):
    """Services read the per-entry runtime records and their entry state."""
    loaded = _entry()
    retrying = _entry(OTHER_EMAIL)
    await _setup(hass, loaded, fake_login)
    retrying.add_to_hass(hass)
    retrying_login = MagicMock(email=OTHER_EMAIL)
    retrying_login.save_cookiefile = AsyncMock()
    retrying_login.close = AsyncMock()
    retrying.runtime_data = AlexaRuntimeData(
        login_obj=retrying_login, config_entry=retrying
    )
    retrying.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    services = AlexaMediaServices(hass)
    accounts = services._get_accounts()
    assert {account.email for account in accounts.values()} == {EMAIL}
    assert OTHER_EMAIL not in {account.email for account in accounts.values()}

    retrying.runtime_data["relogin_unsubs"] = (MagicMock(),)
    recovery = services._get_accounts(require_loaded=False)
    assert OTHER_EMAIL in {account.email for account in recovery.values()}


async def test_abandoned_reauth_keeps_stored_email_and_listener_cleanup(hass):
    """A failed reauth with a new email must not change the live account."""
    from custom_components.alexa_media.config_flow import AlexaMediaFlowHandler

    entry = _entry("old@example.com")
    login = MagicMock(email="old@example.com", url="amazon.com")
    login.session.closed = False
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    runtime = AlexaRuntimeData(login_obj=login, config_entry=entry)
    unsub = MagicMock()
    runtime["relogin_unsubs"] = (unsub,)
    entry.runtime_data = runtime
    entry.add_to_hass(hass)

    flow = AlexaMediaFlowHandler()
    flow.hass = hass
    flow.reauth_entry = entry
    flow._reuse_loaded_login = True
    flow.login = None

    assert flow._reuse_login_for("new@example.com") is None
    # Even a stale shared login email cannot change the stored identity.
    login.email = "new@example.com"
    assert runtime.email == "old@example.com"
    assert get_account(hass, "old@example.com") is runtime
    assert get_account_or_none(hass, "new@example.com") is None
    assert entry.data[CONF_EMAIL] == "old@example.com"

    with patch("custom_components.alexa_media.ALEXA_COMPONENTS", []):
        assert await alexa_media.async_unload_entry(hass, entry)

    unsub.assert_called_once()


async def test_config_flow_reuses_runtime_login_before_an_entry_loads(hass):
    """The reauth step reuses a login owned by an existing runtime record."""
    from custom_components.alexa_media.config_flow import AlexaMediaFlowHandler

    entry = _entry()
    login = MagicMock(email=EMAIL, url="amazon.com")
    login.session.closed = False
    login.save_cookiefile = AsyncMock()
    login.close = AsyncMock()
    login.stats = {"login_timestamp": datetime.now()}
    entry.runtime_data = AlexaRuntimeData(login_obj=login, config_entry=entry)
    entry.add_to_hass(hass)

    flow = AlexaMediaFlowHandler()
    flow.hass = hass
    flow.context = {"entry_id": entry.entry_id}
    flow.config = {
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: "password",
        CONF_URL: "amazon.com",
    }
    flow._reuse_loaded_login = True
    flow.login = None

    result = await flow.async_step_reauth(None)

    assert result["type"] == "form"
    assert flow.login is login
    assert flow._loaded_login is login


def test_runtime_mapping_rejects_unknown_keys():
    """The mapping facade raises KeyError for keys no platform ever set."""
    runtime = AlexaRuntimeData()
    with pytest.raises(KeyError):
        runtime["never_set"]
    assert runtime.get("never_set") is None
    assert runtime.setdefault("platform_value", 1) == 1
    assert runtime.pop("platform_value") == 1
    assert "platform_value" not in runtime


def test_runtime_mapping_keys_are_unique():
    """A field mirrored into ``extra`` must not be yielded twice."""
    runtime = AlexaRuntimeData()
    runtime["login_obj"] = MagicMock()
    runtime["platform_value"] = 1

    keys = list(runtime.keys())
    assert len(keys) == len(set(keys))
    assert keys.count("login_obj") == 1
    assert dict(runtime)["login_obj"] is runtime.login_obj
    pairs = list(runtime.items())
    assert [key for key, _ in pairs] == keys
    assert len(pairs) == len({key for key, _ in pairs})
    items = dict(pairs)
    assert items["login_obj"] is runtime.login_obj
    assert items["platform_value"] == 1
    assert items["http2error"] == 0
    assert len(list(runtime)) == len(keys)


def test_runtime_mapping_stays_synced_with_direct_assignment():
    """A direct field assignment wins over a mirrored mapping value."""
    first, second = MagicMock(), MagicMock()
    runtime = AlexaRuntimeData()
    runtime["login_obj"] = first
    runtime.login_obj = second

    assert runtime["login_obj"] is second
    assert runtime.get("login_obj") is second
    assert dict(runtime)["login_obj"] is second


def test_runtime_mapping_removal_is_consistent():
    """Deleting or popping a field removes it from every mapping view."""
    runtime = AlexaRuntimeData()
    callback = MagicMock()
    runtime["setup_alexa"] = callback

    del runtime["setup_alexa"]
    assert "setup_alexa" not in runtime
    assert "setup_alexa" not in runtime.keys()
    assert runtime.get("setup_alexa") is None
    with pytest.raises(KeyError):
        runtime["setup_alexa"]
    assert runtime.pop("setup_alexa", "missing") == "missing"

    runtime["setup_alexa"] = callback
    assert runtime.pop("setup_alexa") is callback
    assert "setup_alexa" not in runtime
    with pytest.raises(KeyError):
        runtime.pop("setup_alexa")

    # Defaults that were never removed still read normally.
    assert runtime["coordinator"] is None
    assert "coordinator" in runtime


def test_mocked_entry_lookup_returns_the_requested_entry():
    """Each installed entry resolves by its own ID, not the latest one."""
    hass = MagicMock()
    us = install_account(hass, EMAIL, {}, url="amazon.com")
    uk = install_account(hass, EMAIL, {}, url="amazon.co.uk")
    us_entry = us.config_entry
    uk_entry = uk.config_entry

    assert hass.config_entries.async_get_entry(us_entry.entry_id) is us_entry
    assert hass.config_entries.async_get_entry(uk_entry.entry_id) is uk_entry
    assert hass.config_entries.async_get_entry("unknown") is None


def test_mocked_entry_lookup_returns_none_after_removal():
    """A removed entry is gone from both mock views of the registry."""
    hass = MagicMock()
    us = install_account(hass, EMAIL, {}, url="amazon.com")
    uk = install_account(hass, EMAIL, {}, url="amazon.co.uk")
    us_entry = us.config_entry
    uk_entry = uk.config_entry

    remove_account(hass, EMAIL, "amazon.com")

    assert hass.config_entries.async_get_entry(us_entry.entry_id) is None
    assert us_entry not in hass.config_entries.async_entries(DOMAIN)
    assert hass.config_entries.async_get_entry(uk_entry.entry_id) is uk_entry

    # The resolver reads the live registry, so reinstalling resolves again.
    reinstall = install_account(hass, EMAIL, {}, url="amazon.com")
    assert (
        hass.config_entries.async_get_entry(reinstall.config_entry.entry_id)
        is reinstall.config_entry
    )


def test_installed_account_keeps_typed_fields_and_extra_in_sync():
    """Typed keys live on the dataclass; extra only holds untyped keys."""
    hass = MagicMock()
    source = {"http2": "client", "platform_value": 1}
    runtime = install_account(hass, EMAIL, source)

    assert runtime.http2 == "client"
    assert runtime["http2"] == "client"
    assert runtime["platform_value"] == 1
    assert runtime.extra == {"platform_value": 1}

    # The helper no longer keeps the caller's dictionary as an alias.
    source["http2"] = "detached"
    assert runtime.http2 == "client"
    assert runtime["http2"] == "client"

    runtime["http2"] = None
    assert runtime.http2 is None
    assert runtime["http2"] is None
    assert runtime.extra == {"platform_value": 1}
