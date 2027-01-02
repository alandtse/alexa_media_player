"""Edge-case tests for Alexa Media service handlers and helpers."""

from __future__ import annotations

import asyncio
import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexapyLoginError, hide_email
from alexapy.errors import AlexapyConnectionError, AlexapyError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.services import SERVICE_DEFS, AlexaMediaServices

EMAIL = "test@example.com"
OTHER_EMAIL = "other@example.com"
SERIAL = "G090XXXXXXXXXXXX"
ENTITY_ID = "media_player.kitchen_echo"


def _login(email=EMAIL, url="amazon.com"):
    return MagicMock(email=email, url=url)


def _runtime(state=ConfigEntryState.LOADED, login=None, **values):
    return {
        "config_entry": MagicMock(state=state),
        "login_obj": login if login is not None else _login(),
        **values,
    }


def _call(data=None, **kwargs):
    return MagicMock(data={} if data is None else data, context=Context(), **kwargs)


def _hass():
    hass = MagicMock()
    hass.data = {}
    hass.async_create_task = lambda coro, name=None: asyncio.create_task(
        coro, name=name
    )
    return hass


@pytest.mark.asyncio
async def test_unregister_removes_every_service():
    hass = MagicMock()
    services = AlexaMediaServices(hass)

    await services.unregister()

    assert hass.services.async_remove.call_args_list == [
        ((DOMAIN, service_def.name),) for service_def in SERVICE_DEFS
    ]


def test_get_accounts_filters_ineligible_and_supports_recovery():
    hass = _hass()
    recovery = _runtime(
        ConfigEntryState.SETUP_RETRY,
        login=_login(EMAIL),
        relogin_unsubs=[object()],
    )
    no_login = _runtime(
        ConfigEntryState.LOADED,
        login=None,
        relogin_unsubs=[object()],
    )
    install_account(hass, EMAIL, recovery)
    install_account(hass, OTHER_EMAIL, no_login, url="amazon.co.uk")
    third = _runtime(ConfigEntryState.LOADED, login=_login("third@example.com"))
    install_account(hass, "third@example.com", third, url="amazon.de")

    no_login_runtime = next(
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get("email") == OTHER_EMAIL
    )
    no_login_runtime.login_obj = None
    third_runtime = next(
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get("email") == "third@example.com"
    )
    third_runtime.pop("relogin_unsubs", None)

    services = AlexaMediaServices(hass)
    loaded = services._get_accounts(require_loaded=False)

    assert len(loaded) == 1
    assert next(iter(loaded.values())).email == EMAIL


def test_validate_requested_emails_empty_and_missing():
    accounts = {"a": SimpleNamespace(email=EMAIL, login_obj=_login())}
    AlexaMediaServices._validate_requested_emails(None, accounts)
    AlexaMediaServices._validate_requested_emails([], accounts)
    with pytest.raises(
        ServiceValidationError,
        match=f"No eligible Alexa Media account found for: {OTHER_EMAIL}",
    ):
        AlexaMediaServices._validate_requested_emails([OTHER_EMAIL], accounts)


@pytest.mark.asyncio
async def test_force_logout_marks_recovery_accounts(monkeypatch):
    hass = _hass()
    login_a = _login(EMAIL)
    login_b = _login(OTHER_EMAIL)
    install_account(
        hass,
        EMAIL,
        _runtime(
            ConfigEntryState.SETUP_RETRY,
            login=login_a,
            relogin_unsubs=[object()],
        ),
    )
    install_account(
        hass,
        OTHER_EMAIL,
        _runtime(
            ConfigEntryState.SETUP_RETRY,
            login=login_b,
            relogin_unsubs=[object()],
        ),
        url="amazon.co.uk",
    )
    services = AlexaMediaServices(hass)

    assert await services.force_logout(_call({})) is True
    events = [call.kwargs["event_data"] for call in hass.bus.async_fire.call_args_list]
    assert {event["email"] for event in events} == {
        hide_email(EMAIL),
        hide_email(OTHER_EMAIL),
    }

    hass.bus.async_fire.reset_mock()
    assert await services.force_logout(_call({"email": [EMAIL]})) is True
    assert len(hass.bus.async_fire.call_args_list) == 1
    event = hass.bus.async_fire.call_args.kwargs["event_data"]
    assert event["email"] == hide_email(EMAIL)
    assert EMAIL not in str(event)


@pytest.mark.asyncio
async def test_force_logout_warns_when_requested_target_not_reported(
    monkeypatch, caplog
):
    hass = _hass()
    login = _login(EMAIL)
    install_account(
        hass,
        EMAIL,
        _runtime(
            ConfigEntryState.SETUP_RETRY,
            login=login,
            relogin_unsubs=[object()],
        ),
    )
    services = AlexaMediaServices(hass)
    report = MagicMock(return_value=False)
    monkeypatch.setattr(
        "custom_components.alexa_media.services.report_relogin_required", report
    )

    with caplog.at_level(logging.WARNING):
        assert await services.force_logout(_call({"email": [EMAIL]})) is False

    report.assert_called_once_with(hass, login, EMAIL, require_status=False)
    assert "no matching Alexa Media accounts" in caplog.text


@pytest.mark.asyncio
async def test_last_call_handler_requires_registered_function(caplog):
    hass = _hass()
    install_account(hass, EMAIL, _runtime())
    services = AlexaMediaServices(hass, functions={})

    with caplog.at_level(logging.ERROR):
        await services.last_call_handler(_call({"email": ["missing@example.com"]}))

    assert "update_last_called function not registered" in caplog.text


@pytest.mark.asyncio
async def test_last_call_handler_skips_unloading_and_unrequested_accounts():
    hass = _hass()
    login_b = _login(OTHER_EMAIL)
    install_account(
        hass,
        EMAIL,
        _runtime(last_called_service_unloading=True),
    )
    install_account(hass, OTHER_EMAIL, _runtime(login=login_b), url="amazon.co.uk")
    update = AsyncMock()
    services = AlexaMediaServices(hass, functions={"update_last_called": update})

    await services.last_call_handler(_call({"email": [EMAIL]}))

    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_last_call_handler_reuses_and_replaces_tasks():
    hass = _hass()
    login = _login()
    install_account(hass, EMAIL, _runtime(login=login))
    update = AsyncMock()
    services = AlexaMediaServices(hass, functions={"update_last_called": update})

    started = asyncio.Event()
    release = asyncio.Event()

    async def _hold():
        started.set()
        await release.wait()

    existing = asyncio.create_task(_hold())
    await started.wait()
    account = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    account["service_update_last_called_task"] = existing
    account["service_update_last_called_login"] = login
    handler = asyncio.create_task(services.last_call_handler(_call()))
    await asyncio.sleep(0)
    update.assert_not_awaited()
    release.set()
    await handler
    await asyncio.gather(existing, return_exceptions=True)
    update.assert_not_awaited()

    stale = asyncio.create_task(asyncio.sleep(10))
    account["service_update_last_called_task"] = stale
    account["service_update_last_called_login"] = _login()
    await services.last_call_handler(_call())
    await asyncio.gather(stale, return_exceptions=True)
    assert stale.cancelled()
    update.assert_awaited_once_with(login)
    assert "service_update_last_called_task" not in account
    assert "service_update_last_called_login" not in account


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AlexapyLoginError,
        AlexapyConnectionError,
        asyncio.CancelledError,
        RuntimeError,
    ],
)
async def test_last_call_handler_handles_update_errors(monkeypatch, error):
    hass = _hass()
    login = _login()
    install_account(hass, EMAIL, _runtime(login=login))
    update = AsyncMock(side_effect=error)
    services = AlexaMediaServices(hass, functions={"update_last_called": update})

    with patch(
        "custom_components.alexa_media.services.report_relogin_required"
    ) as report:
        await services.last_call_handler(_call())

    if error is AlexapyLoginError:
        report.assert_called_once_with(hass, login, EMAIL)
    else:
        report.assert_not_called()
    update.assert_awaited_once_with(login)


@pytest.mark.asyncio
async def test_restore_volume_missing_registry_state_and_volumes():
    hass = _hass()
    hass.services.async_call = AsyncMock()
    services = AlexaMediaServices(hass)
    call = _call({"entity_id": ENTITY_ID})

    with patch("custom_components.alexa_media.services.er.async_get") as registry:
        registry.return_value.async_get.return_value = None
        assert await services.restore_volume(call) is False

        registry.return_value.async_get.return_value = object()
        hass.states.get.return_value = None
        assert await services.restore_volume(call) is False

        hass.states.get.return_value = SimpleNamespace(attributes={"volume_level": 0.4})
        assert await services.restore_volume(call) is True
        hass.services.async_call.assert_awaited_once_with(
            domain="media_player",
            service="volume_set",
            service_data={"volume_level": 0.4},
            target={"entity_id": ENTITY_ID},
            context=call.context,
            blocking=True,
        )

        hass.services.async_call.reset_mock()
        hass.states.get.return_value = SimpleNamespace(
            attributes={"volume_level": 0.06, "volume_level_restored": True}
        )
        assert await services.restore_volume(call) is False
        hass.services.async_call.assert_not_awaited()

        hass.states.get.return_value = SimpleNamespace(
            attributes={"volume_level": 0, "volume_level_restored": False}
        )
        assert await services.restore_volume(call) is True
        hass.services.async_call.assert_awaited_once_with(
            domain="media_player",
            service="volume_set",
            service_data={"volume_level": 0},
            target={"entity_id": ENTITY_ID},
            context=call.context,
            blocking=True,
        )

        hass.services.async_call.reset_mock()
        hass.states.get.return_value = SimpleNamespace(attributes={})
        assert await services.restore_volume(call) is False
        hass.services.async_call.assert_not_awaited()


def test_resolve_device_edge_cases():
    hass = _hass()
    login = _login()
    install_account(
        hass,
        EMAIL,
        _runtime(
            login=login,
            entities={"media_player": {SERIAL: SimpleNamespace(unique_id="uid")}},
            devices={"media_player": {SERIAL: {"deviceType": "ECHO"}}},
        ),
    )
    services = AlexaMediaServices(hass)
    ctx = patch("custom_components.alexa_media.services.er.async_get")

    with ctx as registry:
        registry.return_value.async_get.return_value = None
        assert services._resolve_device(ENTITY_ID) == (None, None, None)
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform="other", unique_id="uid"
        )
        assert services._resolve_device(ENTITY_ID) == (None, None, None)
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id="uid"
        )
        assert services._resolve_device(ENTITY_ID) == (login, SERIAL, "ECHO")

        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id="other"
        )
        assert services._resolve_device(ENTITY_ID) == (None, None, None)

        entity_map = next(iter(services._get_accounts().values()))["entities"]
        entity_map["media_player"] = "not-a-dict"
        assert services._resolve_device(ENTITY_ID) == (None, None, None)

        entity_map["media_player"] = {SERIAL: SimpleNamespace(unique_id="uid")}
        devices = next(iter(services._get_accounts().values()))["devices"]
        devices["media_player"] = "not-a-dict"
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id="uid"
        )
        assert services._resolve_device(ENTITY_ID) == (login, SERIAL, None)


@pytest.mark.asyncio
async def test_resolve_child_id_directed_id_and_missing_profile():
    services = AlexaMediaServices(_hass())
    login = _login()

    assert (
        await services._resolve_child_id(login, "amzn1.account.CHILD")
        == "amzn1.account.CHILD"
    )

    with patch(
        "custom_components.alexa_media.services.AlexaAPI.get_child_profiles",
        AsyncMock(return_value=None),
    ):
        assert await services._resolve_child_id(login, "Nobody") is None

    with patch(
        "custom_components.alexa_media.services.AlexaAPI.get_child_profiles",
        AsyncMock(
            return_value=[
                {"firstName": None, "directedId": "none"},
                {"firstName": "Alex", "directedId": "directed"},
            ]
        ),
    ):
        assert await services._resolve_child_id(login, "alex") == "directed"


@pytest.mark.asyncio
async def test_amazon_kids_missing_device_and_refresh_branches():
    hass = _hass()
    login = _login()
    other_login = _login(OTHER_EMAIL)
    kids_state = MagicMock(async_refresh=AsyncMock())
    other_state = MagicMock(async_refresh=AsyncMock())
    install_account(
        hass,
        EMAIL,
        _runtime(login=login, amazon_kids=kids_state),
    )
    install_account(
        hass,
        OTHER_EMAIL,
        _runtime(login=other_login, amazon_kids=other_state),
        url="amazon.co.uk",
    )
    services = AlexaMediaServices(hass)
    call = _call({"entity_id": ENTITY_ID, "child": "Alex"})

    with (
        patch.object(services, "_resolve_device", return_value=(None, None, None)),
        patch("custom_components.alexa_media.services.AlexaAPI", autospec=True) as api,
    ):
        assert await services.amazon_kids_enable(call) is False
        assert await services.amazon_kids_disable(call) is False
        api.enable_child_mode.assert_not_awaited()
        api.disable_child_mode.assert_not_awaited()

    with (
        patch.object(
            services,
            "_resolve_device",
            return_value=(login, SERIAL, "ECHO"),
        ),
        patch("custom_components.alexa_media.services.AlexaAPI", autospec=True) as api,
    ):
        api.get_child_profiles = AsyncMock(return_value=[])
        assert await services.amazon_kids_enable(call) is False
        api.enable_child_mode.assert_not_awaited()

    await services._async_refresh_kids(login)
    kids_state.async_refresh.assert_awaited_once_with()
    other_state.async_refresh.assert_not_awaited()
    await services._async_refresh_kids(_login("nobody@example.com"))
    kids_state.async_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_repeat_last_message_error_aggregation():
    hass = _hass()
    good = SimpleNamespace(
        entity_id="media_player.good",
        hass=True,
        async_repeat_last_message=AsyncMock(),
    )
    broken = SimpleNamespace(
        entity_id="media_player.broken",
        hass=True,
        async_repeat_last_message=AsyncMock(side_effect=HomeAssistantError("boom")),
    )
    silent = SimpleNamespace(
        entity_id="media_player.silent",
        hass=True,
        async_repeat_last_message=AsyncMock(side_effect=AlexapyError()),
    )
    disabled = SimpleNamespace(
        entity_id="media_player.disabled",
        hass=None,
        async_repeat_last_message=AsyncMock(),
    )
    install_account(
        hass,
        EMAIL,
        _runtime(
            entities={
                "media_player": {
                    "one": good,
                    "two": broken,
                    "three": silent,
                    "four": disabled,
                }
            }
        ),
    )
    services = AlexaMediaServices(hass)

    await services.repeat_last_message(_call({"entity_id": ["media_player.good"]}))
    good.async_repeat_last_message.assert_awaited_once_with()

    with pytest.raises(ServiceValidationError) as validation:
        await services.repeat_last_message(
            _call({"entity_id": ["media_player.missing1", "media_player.missing2"]})
        )
    assert "media_player.missing1" in str(validation.value)
    assert "media_player.missing2" in str(validation.value)

    with pytest.raises(HomeAssistantError) as error:
        await services.repeat_last_message(
            _call(
                {
                    "entity_id": [
                        "media_player.broken",
                        "media_player.silent",
                        "media_player.missing",
                    ]
                }
            )
        )
    assert "media_player.broken: boom" in str(error.value)
    assert "media_player.silent: AlexapyError" in str(error.value)

    unexpected = SimpleNamespace(
        entity_id="media_player.unexpected",
        hass=True,
        async_repeat_last_message=AsyncMock(side_effect=RuntimeError("raw")),
    )
    account = next(iter(services._get_accounts().values()))
    account["entities"]["media_player"]["five"] = unexpected
    with pytest.raises(RuntimeError, match="raw"):
        await services.repeat_last_message(
            _call({"entity_id": ["media_player.unexpected"]})
        )


@pytest.mark.asyncio
async def test_cached_music_assets_skips_non_mapping_notifications_and_invalid_id():
    hass = _hass()
    login = _login()
    install_account(
        hass,
        EMAIL,
        _runtime(
            login=login,
            notifications={
                SERIAL: "not-a-dict",
                "second": {
                    "Alarm": {
                        "ok": {
                            "provider": "Amazon Music",
                            "musicEntity": "Enya",
                            "musicAlarmId": "bad",
                        }
                    }
                },
            },
        ),
    )
    services = AlexaMediaServices(hass, functions={})
    assert services._cached_music_assets(login) == {}

    with (
        patch.object(
            services,
            "_cached_music_assets",
            return_value={"amazon music\nenya": "not-a-uuid"},
        ),
        patch.object(services, "_resolve_device", return_value=(login, SERIAL, "ECHO")),
        patch("custom_components.alexa_media.services.AlexaAPI", autospec=True) as api,
        pytest.raises(ServiceValidationError, match="Cached music alarm ID is invalid"),
    ):
        await services.create_alarm(
            _call(
                {
                    "entity_id": ENTITY_ID,
                    "time": datetime.time(8, 0),
                    "days": [],
                    "alarm_type": "music",
                    "music_provider": "Amazon Music",
                    "music_entity": "Enya",
                }
            )
        )
    api.create_alarm.assert_not_called()


def _history_services():
    hass = _hass()
    login = _login()
    install_account(hass, EMAIL, _runtime(login=login))
    hass.states.get.return_value = SimpleNamespace(
        state="idle", attributes={}, state_info={}
    )
    hass.states.async_set = MagicMock()
    services = AlexaMediaServices(hass)
    return services, login, hass


@pytest.mark.asyncio
@pytest.mark.parametrize("entries", ["not-an-int", None, 0, -2])
async def test_get_history_records_rejects_bad_entry_count(entries):
    services, login, hass = _history_services()
    call = _call({"entity_id": ENTITY_ID, "entries": entries})

    with patch(
        "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
        AsyncMock(),
    ) as history:
        assert await services.get_history_records(call) is False

    history.assert_not_awaited()
    hass.states.async_set.assert_not_called()


@pytest.mark.asyncio
async def test_get_history_records_rejects_unknown_entity():
    services, login, hass = _history_services()
    call = _call({"entity_id": ENTITY_ID, "entries": 5})
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(),
        ) as history,
    ):
        registry.return_value.async_get.return_value = None
        assert await services.get_history_records(call) is False
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform="other", unique_id=SERIAL
        )
        assert await services.get_history_records(call) is False

    history.assert_not_awaited()
    hass.states.async_set.assert_not_called()


@pytest.mark.asyncio
async def test_get_history_records_filters_empty_and_sorts():
    services, _, hass = _history_services()
    call = _call({"entity_id": ENTITY_ID, "entries": 2})
    records = [
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 30,
            "description": {"summary": ""},
        },
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 30,
            "description": {"summary": ","},
        },
        {
            "deviceSerialNumber": "OTHER",
            "creationTimestamp": 30,
            "description": {"summary": "Wrong"},
        },
        {"deviceSerialNumber": SERIAL, "description": {"summary": "No time"}},
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 10,
            "description": {"summary": "Older"},
            "alexaResponse": "yes",
        },
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 20,
            "description": {"summary": "Newer"},
        },
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 5,
            "description": {"summary": "Older still"},
        },
    ]
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(return_value=records),
        ),
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        assert await services.get_history_records(call) is True

    new_attributes = hass.states.async_set.call_args.args[2]
    assert [item["summary"] for item in new_attributes["history_records"]] == [
        "Newer",
        "Older",
    ]
    assert new_attributes["history_records"][1]["response"] == "yes"


@pytest.mark.asyncio
async def test_get_history_records_empty_history_and_missing_state():
    services, _, hass = _history_services()
    call = _call({"entity_id": ENTITY_ID, "entries": 5})
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(return_value=[]),
        ),
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        assert await services.get_history_records(call) is True
        assert hass.states.async_set.call_args.args[2]["history_records"] == []

        hass.states.get.return_value = None
        assert await services.get_history_records(call) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AlexapyConnectionError,
        AlexapyLoginError,
        RuntimeError,
        asyncio.CancelledError,
    ],
)
async def test_get_history_records_handles_account_errors(error):
    services, login, hass = _history_services()
    previous = [{"timestamp": 1, "summary": "Previous"}]
    hass.states.get.return_value.attributes = {"history_records": previous}
    call = _call({"entity_id": ENTITY_ID, "entries": 5})
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(side_effect=error),
        ),
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as report,
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        if error is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await services.get_history_records(call)
        else:
            with pytest.raises(
                HomeAssistantError, match="existing records were preserved"
            ):
                await services.get_history_records(call)
        if error is AlexapyLoginError:
            report.assert_called_once_with(services.hass, login, EMAIL)
        else:
            report.assert_not_called()
    hass.states.async_set.assert_not_called()
    assert hass.states.get.return_value.attributes["history_records"] == previous


@pytest.mark.asyncio
async def test_get_history_records_failed_response_preserves_records():
    """alexapy reports an HTTP error or invalid payload by returning None."""
    services, _, hass = _history_services()
    call = _call({"entity_id": ENTITY_ID, "entries": 5})
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(return_value=None),
        ),
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        with pytest.raises(HomeAssistantError, match="existing records were preserved"):
            await services.get_history_records(call)
    hass.states.async_set.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_first", [False, True])
async def test_get_history_records_partial_failure_preserves_state_and_recovers(
    failure_first,
):
    services, _, hass = _history_services()
    install_account(hass, OTHER_EMAIL, _runtime(login=_login(OTHER_EMAIL)))
    previous = [{"timestamp": 1, "summary": "Previous"}]
    hass.states.get.return_value.attributes = {
        "history_records": previous,
        "unrelated": "preserved",
    }
    records = [
        {
            "deviceSerialNumber": SERIAL,
            "creationTimestamp": 2,
            "description": {"summary": "New"},
        }
    ]
    results = [RuntimeError("read failed"), records]
    if not failure_first:
        results.reverse()
    call = _call({"entity_id": ENTITY_ID, "entries": 5})
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(side_effect=results + [records, []]),
        ) as history,
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        with pytest.raises(HomeAssistantError, match="existing records were preserved"):
            await services.get_history_records(call)
        assert history.await_count == 2
        hass.states.async_set.assert_not_called()
        assert hass.states.get.return_value.attributes["history_records"] == previous

        assert await services.get_history_records(call) is True

    attributes = hass.states.async_set.call_args.args[2]
    assert attributes["history_records"] == [
        {"timestamp": 2, "summary": "New", "response": ""}
    ]
    assert attributes["unrelated"] == "preserved"


@pytest.mark.asyncio
async def test_registered_history_failure_preserves_records(hass):
    login = _login()
    install_account(hass, EMAIL, _runtime(login=login))
    previous = [{"timestamp": 1, "summary": "Previous"}]
    hass.states.async_set(
        ENTITY_ID, "idle", {"history_records": previous, "unrelated": "preserved"}
    )
    await AlexaMediaServices(hass).register()
    with (
        patch("custom_components.alexa_media.services.er.async_get") as registry,
        patch(
            "custom_components.alexa_media.services.AlexaAPI.get_customer_history_records",
            AsyncMock(side_effect=AlexapyConnectionError),
        ),
        pytest.raises(HomeAssistantError, match="existing records were preserved"),
    ):
        registry.return_value.async_get.return_value = SimpleNamespace(
            platform=DOMAIN, unique_id=SERIAL
        )
        await hass.services.async_call(
            DOMAIN,
            "get_history_records",
            {"entity_id": ENTITY_ID, "entries": 5},
            blocking=True,
        )

    state = hass.states.get(ENTITY_ID)
    assert state.state == "idle"
    assert state.attributes["history_records"] == previous
    assert state.attributes["unrelated"] == "preserved"


@pytest.mark.asyncio
async def test_enable_network_discovery_sets_flags_and_handles_missing_key():
    hass = _hass()
    login_a = _login()
    login_b = _login(OTHER_EMAIL)
    install_account(
        hass,
        EMAIL,
        _runtime(login=login_a, should_get_network=False),
    )
    install_account(
        hass,
        OTHER_EMAIL,
        _runtime(login=login_b, should_get_network=False),
        url="amazon.co.uk",
    )
    services = AlexaMediaServices(hass)
    runtime_a, runtime_b = (
        entry.runtime_data for entry in hass.config_entries.async_entries(DOMAIN)
    )
    await services.enable_network_discovery(
        MagicMock(data={"email": [EMAIL]}, context=Context())
    )
    assert runtime_a.should_get_network is True
    assert runtime_b.should_get_network is False

    runtime_a["should_get_network"] = False
    runtime_b.pop("should_get_network")
    await services.enable_network_discovery(MagicMock(data=None, context=Context()))
    assert runtime_a.should_get_network is True
    assert "should_get_network" not in runtime_b

    runtime_b["should_get_network"] = False
    await services.enable_network_discovery(MagicMock(data=None, context=Context()))
    assert runtime_b.should_get_network is True


@pytest.mark.asyncio
async def test_enable_network_discovery_warns_when_no_account_matches(caplog):
    hass = _hass()
    install_account(hass, EMAIL, _runtime())
    services = AlexaMediaServices(hass)
    services._validate_requested_emails = lambda *_args: None

    with caplog.at_level(logging.WARNING):
        await services.enable_network_discovery(
            MagicMock(data={"email": ["missing@example.com"]}, context=Context())
        )

    assert "no matching Alexa Media accounts" in caplog.text
    assert "missing@example.com" in caplog.text


@pytest.mark.asyncio
async def test_smart_home_account_rejects_duplicate_email_accounts():
    hass = _hass()
    install_account(hass, EMAIL, _runtime(login=_login()))
    install_account(
        hass,
        EMAIL,
        _runtime(login=_login(url="amazon.co.uk")),
        url="amazon.co.uk",
    )
    services = AlexaMediaServices(hass)

    with pytest.raises(ServiceValidationError, match="Multiple Alexa accounts use"):
        await services._smart_home_account(
            MagicMock(data={"email": EMAIL}, context=Context())
        )
