"""Exercise mobile alert refresh and recovery through the integration."""

from datetime import timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import alexa_media as amp
from custom_components.alexa_media import mobile_app as mobile

TIMER_ID = "12345678-1234-1234-1234-123456789abc_TIMER"
KEY = ("phone", TIMER_ID)


def account():
    return {
        "devices": {
            "media_player": {
                "phone": {mobile.MOBILE_APP: True, "deviceType": mobile.ANDROID_TYPE}
            }
        }
    }


@pytest.mark.asyncio
async def test_alarm_snapshot_retained_and_recovered(monkeypatch):
    login = SimpleNamespace(email="test@example.com")
    state = account()
    alarm = {
        "alarmToken": "alarm",
        "endpointIds": [f"phone@{mobile.ANDROID_TYPE}"],
        "status": "ON",
        "trigger": {"scheduledTime": "2026-12-23T18:00:00", "timeZoneId": "UTC"},
    }
    get_alarms = AsyncMock(side_effect=[[alarm], RuntimeError(), [], None])
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", get_alarms, raising=False)
    # Avoid relying on the host's installed timezone database.
    monkeypatch.setattr(mobile, "ZoneInfo", lambda _: timezone.utc)
    legacy = [{"type": "Reminder"}]

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, legacy, lambda: True
        )

    state["devices"]["media_player"].clear()
    assert await refresh() == legacy
    get_alarms.assert_not_awaited()
    state.update(account())
    rows = await refresh()
    assert state["mobile_alarm_snapshot_ready"]
    assert rows[1]["deviceSerialNumber"] == "phone"
    rows[1]["status"] = "OFF"
    assert (await refresh())[1]["status"] == "ON"
    assert state["mobile_alarm_retry_at"] > time.monotonic()
    assert (await refresh())[1]["status"] == "ON"
    assert get_alarms.await_count == 2
    state["mobile_alarm_retry_at"] = 0
    assert await refresh() == legacy
    assert await refresh() == legacy


@pytest.mark.asyncio
async def test_timer_recovery_backoff_and_removal(monkeypatch):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    state["mobile_timer_known"] = {KEY: deadline}
    state["mobile_timer_recovery"] = {KEY}
    store = SimpleNamespace(async_save=AsyncMock())
    state["mobile_timer_store"] = store
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    get_timer = AsyncMock(
        side_effect=[
            (429, None),
            (
                200,
                {
                    "id": TIMER_ID,
                    "status": "ON",
                    "triggerTime": deadline,
                    "duration": "PT10M",
                },
            ),
            (404, None),
        ]
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", get_timer, raising=False)
    unsubscribe = Mock()
    schedule = Mock(return_value=unsubscribe)
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, [], lambda: True
        )

    assert await refresh() == []
    assert state["mobile_timer_retry_at"] > time.monotonic()
    schedule.assert_called_once()
    assert await refresh() == []
    assert get_timer.await_count == 1
    state["mobile_timer_retry_at"] = 0
    rows = await refresh()
    assert rows[0]["deviceSerialNumber"] == "phone"
    assert rows[0]["remainingTime"] > 0
    assert state["mobile_timer_observed"] == {"phone"}
    unsubscribe.assert_called_once()
    state["mobile_timer_hints"][KEY] = (time.monotonic(), "DELETE")
    assert await refresh() == []
    assert state["mobile_timer_known"] == {}
    assert state["mobile_timer_rows"] == {}
    assert state["mobile_timer_recovery"] == set()
    assert store.async_save.await_count == 2


@pytest.mark.asyncio
async def test_timer_storage_failure_and_retry(monkeypatch):
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    data = mobile.serialize_mobile_timer_ids({KEY: deadline})
    storage = SimpleNamespace(
        async_load=AsyncMock(return_value=data),
        async_save=AsyncMock(side_effect=[OSError(), None]),
    )
    monkeypatch.setattr(amp, "mobile_timer_store", Mock(return_value=storage))
    state = {}
    await amp.async_load_mobile_timer_ids(None, state, "entry")
    await amp.async_load_mobile_timer_ids(None, state, "entry")
    storage.async_load.assert_awaited_once()
    assert state["mobile_timer_recovery"] == {KEY}
    assert "mobile_timer_rows" not in state
    await amp.async_save_mobile_timer_ids(state)
    storage.async_save.assert_not_awaited()
    state["mobile_timer_known"] = {}
    await amp.async_save_mobile_timer_ids(state)
    assert state["mobile_timer_saved"] == data
    await amp.async_save_mobile_timer_ids(state)
    assert state["mobile_timer_saved"] == mobile.serialize_mobile_timer_ids({})
    storage.async_load.side_effect = OSError()
    failed = {}
    await amp.async_load_mobile_timer_ids(None, failed, "other")
    assert "mobile_timer_store" not in failed
    assert not failed.get("mobile_timer_store_loaded")
    storage.async_load.side_effect = None
    await amp.async_load_mobile_timer_ids(None, failed, "other")
    assert failed["mobile_timer_recovery"] == {KEY}


@pytest.mark.asyncio
async def test_live_hint_retries_and_callback_uses_owner(monkeypatch):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    state["mobile_timer_hints"] = {KEY: (time.monotonic(), "CREATE")}
    state["schedule_notifications_refresh"] = Mock()
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    timer = AsyncMock(
        side_effect=[
            (429, None),
            (
                200,
                {
                    "id": TIMER_ID,
                    "status": "ON",
                    "triggerTime": (
                        amp.dt.utcnow() + timedelta(minutes=10)
                    ).isoformat(),
                },
            ),
        ]
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, [], lambda: True
        )

    assert await refresh() == []
    assert KEY in state["mobile_timer_hints"]
    schedule.call_args.args[2](None)
    state["schedule_notifications_refresh"].assert_called_once_with(
        None, login.email, reason="mobile_timer_recovery"
    )
    state["mobile_timer_retry_at"] = 0
    assert (await refresh())[0]["deviceSerialNumber"] == "phone"
    assert state["mobile_timer_hints"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_alarms", "get_timer"])
async def test_mobile_authentication_error_propagates(monkeypatch, method):
    state = account()
    state["mobile_timer_hints"] = {KEY: (time.monotonic(), "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(
        amp.AlexaAPI,
        method,
        AsyncMock(side_effect=amp.AlexapyLoginError("login")),
        raising=False,
    )
    with pytest.raises(amp.AlexapyLoginError):
        await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: True
        )
