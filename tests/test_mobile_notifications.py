"""Exercise mobile alert refresh and recovery through the integration."""

import asyncio
from datetime import timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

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
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)
    state["schedule_mobile_notification_refresh"] = Mock()
    alarm = {
        "alarmToken": "alarm",
        "endpointIds": [f"phone@{mobile.ANDROID_TYPE}"],
        "status": "ON",
        "trigger": {"scheduledTime": "2026-12-23T18:00:00", "timeZoneId": "UTC"},
    }
    get_alarms = AsyncMock(side_effect=[[alarm], RuntimeError(), None, []])
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", get_alarms, raising=False)
    # Avoid relying on the host's installed timezone database.
    monkeypatch.setattr(mobile, "ZoneInfo", lambda _: timezone.utc)
    legacy = [{"type": "Reminder"}]

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, legacy, lambda: state
        )

    state["devices"]["media_player"].clear()
    assert await refresh() == legacy
    get_alarms.assert_not_awaited()
    state.update(account())
    rows = await refresh()
    assert state["mobile_alarm_observed"] == {"phone"}
    assert rows[1]["deviceSerialNumber"] == "phone"
    rows[1]["status"] = "OFF"
    assert (await refresh())[1]["status"] == "ON"
    assert state["mobile_alarm_retry_at"] == 160
    assert schedule.call_args.args[1] == 60
    clock.now += 10
    assert (await refresh())[1]["status"] == "ON"
    assert get_alarms.await_count == 2
    schedule.assert_called_once()
    assert state["mobile_timer_recovery_at"] == 160
    clock.now += 50
    schedule.call_args.args[2](None)
    state["schedule_mobile_notification_refresh"].assert_called_once()
    assert (await refresh())[1]["status"] == "ON"
    assert state["mobile_alarm_retry_at"] == 220
    assert schedule.call_args.args[1] == 60
    clock.now += 60
    schedule.call_args.args[2](None)
    assert await refresh() == legacy
    assert get_alarms.await_count == 4
    assert not state["mobile_alarm_retry_at"]
    assert "mobile_timer_recovery_unsub" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("work", ["timer", "storage"])
async def test_alarm_retry_does_not_postpone_pending_recovery(monkeypatch, work):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    unsubscribe = Mock()
    schedule = Mock(side_effect=[unsubscribe, Mock()])
    monkeypatch.setattr(amp, "async_call_later", schedule)
    state["schedule_mobile_notification_refresh"] = Mock()
    alarms = AsyncMock(side_effect=[[], None, []])
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", alarms, raising=False)
    timer = AsyncMock(side_effect=[(429, None), (404, None)])
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    state["mobile_timer_known"] = {KEY: deadline}
    if work == "timer":
        state["mobile_timer_recovery"] = {KEY}
    else:
        payload = {
            "timers": [{"serial": KEY[0], "id": TIMER_ID, "trigger_time": deadline}]
        }
        save = AsyncMock(side_effect=[OSError(), OSError(), OSError(), None])
        state["mobile_timer_store"] = SimpleNamespace(async_save=save)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, [], lambda: state
        )

    assert await refresh() == []
    assert state["mobile_timer_recovery_at"] == 165
    first_callback = schedule.call_args.args[2]
    clock.now = 110
    assert await refresh() == []
    assert state["mobile_alarm_retry_at"] == 170
    assert state["mobile_timer_recovery_at"] == 165
    clock.now = 164.5
    assert await refresh() == []
    schedule.assert_called_once()
    unsubscribe.assert_not_called()
    if work == "timer":
        timer.assert_awaited_once_with(login, TIMER_ID)
    else:
        timer.assert_not_called()
        assert save.await_args_list == [call(payload)] * 3
        assert "mobile_timer_saved" not in state
    assert alarms.await_count == 2
    clock.now = 165
    first_callback(None)
    state["schedule_mobile_notification_refresh"].assert_called_once()
    assert await refresh() == []
    if work == "timer":
        assert timer.await_args_list == [call(login, TIMER_ID)] * 2
    else:
        timer.assert_not_called()
        assert save.await_args_list == [call(payload)] * 4
        assert state["mobile_timer_saved"] == payload
    assert state["mobile_timer_recovery_at"] == 170
    assert schedule.call_args.args[1] == 5
    assert alarms.await_count == 2
    clock.now = 170
    schedule.call_args.args[2](None)
    assert await refresh() == []
    assert alarms.await_count == 3
    assert "mobile_timer_recovery_unsub" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "throttled",
    [(429, None), amp.AlexapyTooManyRequestsError("discovery throttled")],
    ids=["timer-response", "host-discovery"],
)
async def test_timer_recovery_backoff_and_removal(monkeypatch, throttled):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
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
            throttled,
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
    assert state["mobile_timer_retry_at"] > clock.now
    schedule.assert_called_once()
    assert await refresh() == []
    assert get_timer.await_count == 1
    clock.now += 65
    rows = await refresh()
    assert rows[0]["deviceSerialNumber"] == "phone"
    assert rows[0]["remainingTime"] > 0
    assert state["mobile_timer_observed"] == {"phone"}
    unsubscribe.assert_called_once()
    state["mobile_timer_hints"][KEY] = (clock.now, "DELETE")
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
@pytest.mark.parametrize(
    "throttled",
    [(429, None), amp.AlexapyTooManyRequestsError("discovery throttled")],
    ids=["timer-response", "host-discovery"],
)
@pytest.mark.parametrize("owns_account", [True, False])
async def test_live_hint_retries_and_callback_uses_owner(
    monkeypatch, throttled, owns_account
):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    state["schedule_mobile_notification_refresh"] = Mock()
    state["schedule_notifications_refresh"] = Mock()
    owner = SimpleNamespace(account=state)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    timer = AsyncMock(
        side_effect=[
            throttled,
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
            None, state, login, [], lambda: owner.account
        )

    assert await refresh() == []
    assert KEY in state["mobile_timer_hints"]
    if not owns_account:
        owner.account = account()
    schedule.call_args.args[2](None)
    if owns_account:
        state["schedule_mobile_notification_refresh"].assert_called_once_with()
    else:
        state["schedule_mobile_notification_refresh"].assert_not_called()
    state["schedule_notifications_refresh"].assert_not_called()
    owner.account = state
    clock.now += 59
    assert await refresh() == []
    assert timer.await_count == 1
    clock.now += 6
    assert (await refresh())[0]["deviceSerialNumber"] == "phone"
    assert state["mobile_timer_hints"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raises", [False, True], ids=["timer-response", "host-discovery"]
)
async def test_timer_throttle_stops_batch_even_if_hint_changes(monkeypatch, raises):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    other_id = "12345678-1234-1234-1234-123456789abd_TIMER"
    other_key = ("phone", other_id)
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(amp, "async_call_later", Mock(return_value=Mock()))

    def payload(timer_id):
        return {"id": timer_id, "status": "ON", "triggerTime": deadline}

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, login, [], lambda: True
        )

    timer = AsyncMock(return_value=(200, payload(TIMER_ID)))
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    confirmed = state["mobile_timer_rows"][KEY].copy()
    state["mobile_timer_hints"] = {
        KEY: (clock.now, "UPDATE"),
        other_key: (clock.now, "CREATE"),
    }

    async def throttled(_login, timer_id):
        assert timer_id == other_id
        # A push changes the hint while the network request is outstanding.
        state["mobile_timer_hints"][other_key] = (clock.now, "UPDATE")
        if raises:
            raise amp.AlexapyTooManyRequestsError("discovery throttled")
        return 429, None

    timer.reset_mock()
    timer.side_effect = throttled
    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    timer.assert_awaited_once_with(login, other_id)
    assert state["mobile_timer_retry_at"] == 160.0
    assert state["mobile_timer_rows"] == {KEY: confirmed}
    assert state["mobile_timer_known"] == {KEY: deadline}
    assert set(state["mobile_timer_hints"]) == {KEY, other_key}
    clock.now += 59
    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    assert timer.await_count == 1

    clock.now += 1
    # The throttled key was attempted; the untouched hint is now first.
    timer.side_effect = [(200, payload(TIMER_ID)), (200, payload(other_id))]
    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    assert timer.await_count == 2
    clock.now += 5
    assert {row["id"] for row in await refresh()} == {TIMER_ID, other_id}
    assert timer.await_count == 3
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
    login = SimpleNamespace(email="test@example.com")
    recover = AsyncMock(return_value=False)
    monkeypatch.setattr(amp, "async_recover_login", recover)
    with pytest.raises(amp.AlexapyLoginError):
        await amp.async_merge_mobile_notifications(
            None, state, login, [], lambda: state
        )
    recover.assert_awaited_once_with(None, login)


@pytest.mark.asyncio
async def test_live_hint_expires_after_bounded_retry_window(monkeypatch):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    timer = AsyncMock(return_value=(429, None))
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: True
        )

    assert await refresh() == []
    clock.now += 65
    schedule.call_args.args[2](None)
    assert await refresh() == []
    assert timer.await_count == 2
    assert KEY in state["mobile_timer_hints"]
    clock.now += 55
    assert await refresh() == []
    assert KEY in state["mobile_timer_hints"]  # exactly 120 seconds
    clock.now += 10
    assert await refresh() == []
    assert timer.await_count == 2
    assert state["mobile_timer_hints"] == {}
    assert state["mobile_timer_known"] == {}
    assert "mobile_timer_recovery_unsub" not in state


@pytest.mark.asyncio
async def test_legacy_snapshot_published_before_mobile_io(monkeypatch):
    state = account()
    login = SimpleNamespace(email="test@example.com")
    blocked = asyncio.Event()
    entered = asyncio.Event()

    async def slow_alarm(_login):
        entered.set()
        await blocked.wait()
        return []

    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", slow_alarm, raising=False)
    publish = Mock()
    older = [{"type": "Alarm", "deviceSerialNumber": "echo", "status": "ON"}]
    newer = [{"type": "Alarm", "deviceSerialNumber": "echo", "status": "OFF"}]

    async def refresh(rows, read_started):
        await amp.async_publish_notification_snapshot(
            None, state, login, rows, lambda: state, publish, read_started=read_started
        )

    first = asyncio.create_task(refresh(older, 10.0))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        publish.assert_called_once_with(
            older, state["legacy_notification_timestamp"], read_started=10.0
        )
        second = asyncio.create_task(refresh(newer, 20.0))
        try:
            await asyncio.sleep(0)
            assert publish.call_args.args[0] == newer
            receipt = publish.call_args.args[1]
            assert state["legacy_notification_read_started"] == 20.0
            # An unrelated account watermark must not relabel the cached rows.
            state["notifications_read_started"] = 30.0
            blocked.set()
            await asyncio.gather(first, second)
            assert all(
                call.args == (newer, receipt) and call.kwargs == {"read_started": 20.0}
                for call in publish.call_args_list[1:]
            )
        finally:
            if not second.done():
                second.cancel()
                await asyncio.gather(second, return_exceptions=True)
    finally:
        if not first.done():
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_mobile_auth_failure_does_not_discard_legacy_snapshot(monkeypatch):
    state = account()
    legacy = [{"type": "Reminder", "deviceSerialNumber": "echo"}]
    publish = Mock()
    monkeypatch.setattr(
        amp.AlexaAPI,
        "get_alarms",
        AsyncMock(side_effect=amp.AlexapyLoginError("login")),
        raising=False,
    )
    monkeypatch.setattr(amp, "async_recover_login", AsyncMock(return_value=False))
    with pytest.raises(amp.AlexapyLoginError):
        await amp.async_publish_notification_snapshot(
            None,
            state,
            SimpleNamespace(email="test@example.com"),
            legacy,
            lambda: state,
            publish,
            read_started=10.0,
        )
    publish.assert_called_once_with(
        legacy, state["legacy_notification_timestamp"], read_started=10.0
    )


@pytest.mark.asyncio
async def test_mobile_timer_read_timeout_keeps_pending_hint(monkeypatch):
    state = account()
    state["mobile_timer_hints"] = {KEY: (time.monotonic(), "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    entered = asyncio.Event()

    async def stalled_timer(_login, _timer_id):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(amp.AlexaAPI, "get_timer", stalled_timer, raising=False)
    monkeypatch.setattr(
        amp,
        "asyncio",
        SimpleNamespace(Lock=asyncio.Lock, timeout=lambda _: asyncio.timeout(0.01)),
    )
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)
    assert (
        await asyncio.wait_for(
            amp.async_merge_mobile_notifications(
                None, state, SimpleNamespace(email="test@example.com"), [], lambda: True
            ),
            timeout=1,
        )
        == []
    )
    assert entered.is_set()
    assert KEY in state["mobile_timer_hints"]
    schedule.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["hints", "recovery"])
async def test_failed_timer_ids_do_not_starve_later_ids(monkeypatch, source):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    ids = [f"{index:08d}-1234-1234-1234-123456789abc_TIMER" for index in range(5)]
    keys = [("phone", timer_id) for timer_id in ids]
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    if source == "hints":
        state["mobile_timer_hints"] = {
            key: (clock.now, "CREATE") for key in reversed(keys)
        }
    else:
        state["mobile_timer_known"] = dict.fromkeys(keys, deadline)
        state["mobile_timer_recovery"] = set(keys)

    async def lookup(_login, timer_id):
        if timer_id != ids[-1]:
            raise RuntimeError("temporary failure")
        return 200, {"id": timer_id, "status": "ON", "triggerTime": deadline}

    timer = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: True
        )

    assert await refresh() == []
    assert [call.args[1] for call in timer.await_args_list] == ids[:4]
    assert schedule.call_args.args[1] == 1
    clock.now += 1
    schedule.call_args.args[2](None)
    assert [row["id"] for row in await refresh()] == [ids[-1]]
    assert [call.args[1] for call in timer.await_args_list[4:]] == [ids[-1]]
    assert schedule.call_args.args[1] == 64
    clock.now += 64
    schedule.call_args.args[2](None)
    assert [row["id"] for row in await refresh()] == [ids[-1]]
    assert [call.args[1] for call in timer.await_args_list[5:]] == ids[:4]


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_failed_timer_retries_respect_each_attempt_deadline(monkeypatch, raises):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    other_id = "12345678-1234-1234-1234-123456789abd_TIMER"
    other_key = ("phone", other_id)
    hints = state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    timer = AsyncMock(
        side_effect=RuntimeError("temporary failure") if raises else None,
        return_value=(500, None),
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: state
        )

    assert await refresh() == []
    assert timer.await_count == 1
    # An unsolicited push must not shorten the failed lookup's cooldown.
    clock.now += 5
    hints[KEY] = (clock.now, "UPDATE")
    assert await refresh() == []
    assert timer.await_count == 1
    # New IDs can still be read immediately.
    clock.now += 5
    hints[other_key] = (clock.now, "CREATE")
    assert await refresh() == []
    assert [call.args[1] for call in timer.await_args_list] == [TIMER_ID, other_id]
    clock.now = 164
    assert await refresh() == []
    assert timer.await_count == 2
    clock.now = 165
    assert await refresh() == []
    assert [call.args[1] for call in timer.await_args_list[2:]] == [TIMER_ID]
    assert schedule.call_args.args[1] == 10
    clock.now = 175
    assert await refresh() == []
    assert [call.args[1] for call in timer.await_args_list[2:]] == [TIMER_ID, other_id]
    assert await refresh() == []
    assert timer.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["valid", "missing", "malformed", "failed"])
async def test_superseded_timer_read_revalidates_overlapping_delete(
    monkeypatch, outcome
):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hints = state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    deadline = (amp.dt.utcnow() + timedelta(minutes=2)).isoformat()
    payload = {"id": TIMER_ID, "status": "ON", "triggerTime": deadline}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    timer = AsyncMock(return_value=(200, payload))
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: state
        )

    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    run = state["mobile_timer_runs"][KEY]
    hints[KEY] = (clock.now, "UPDATE")

    async def overlapping_delete(_login, _timer_id):
        hints[KEY] = (clock.now, "DELETE")
        return {
            "valid": (200, payload),
            "missing": (404, None),
            "malformed": (200, {"id": TIMER_ID}),
            "failed": (500, None),
        }[outcome]

    timer.side_effect = overlapping_delete
    assert [row["id"] for row in await refresh()] == [TIMER_ID]
    assert hints[KEY][1] == "DELETE"
    assert state["mobile_timer_runs"][KEY] is run
    assert not run.cancelled
    authoritative = outcome in ("valid", "missing")
    assert (KEY not in state["mobile_timer_attempted"]) is authoritative
    assert schedule.call_args.args[1] == (1 if authoritative else 65)

    clock.now += 1
    timer.side_effect = None
    timer.return_value = (404, None)
    if not authoritative:
        assert [row["id"] for row in await refresh()] == [TIMER_ID]
        assert timer.await_count == 2
        clock.now += 64
    assert await refresh() == []
    assert timer.await_count == 3
    assert run.cancelled
    assert KEY not in hints
    assert KEY not in state["mobile_timer_runs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["DELETE", "DELETED", "UPDATE"])
async def test_unconfirmed_create_superseded_during_missing_read(monkeypatch, event):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hints = state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )

    async def overlapping_hint(_login, _timer_id):
        hints[KEY] = (clock.now, event)
        return 404, None

    timer = AsyncMock(side_effect=overlapping_hint)
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: state
        )

    assert await refresh() == []
    assert hints[KEY][1] == event
    assert not state["mobile_timer_observed"]
    assert not state["mobile_timer_runs"]
    deleting = event in ("DELETE", "DELETED")
    assert (KEY not in state["mobile_timer_attempted"]) is deleting
    assert schedule.call_args.args[1] == (1 if deleting else 65)

    clock.now += 1
    timer.side_effect = None
    timer.return_value = (404, None)
    assert await refresh() == []
    if deleting:
        assert timer.await_count == 2
        assert KEY not in hints
        assert state["mobile_timer_observed"] == {"phone"}
    else:
        assert timer.await_count == 1
        assert hints[KEY][1] == event
        assert not state["mobile_timer_observed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refused", "recovered", "repeated_error"])
@pytest.mark.parametrize("method", ["get_alarms", "get_timer"])
async def test_mobile_worker_retries_recovered_login(monkeypatch, outcome, method):
    state = account()
    state["login_obj"] = SimpleNamespace(email="test@example.com")
    state["mobile_timer_hints"] = {KEY: (time.monotonic(), "DELETE")}
    state["mobile_notification_pending"] = True
    alarm_read = AsyncMock(return_value=[])
    timer_read = AsyncMock(return_value=(404, None))
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", alarm_read, raising=False)
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer_read, raising=False)
    read = alarm_read if method == "get_alarms" else timer_read

    async def fail(*_args):
        if outcome != "recovered" or read.await_count == 1:
            state["mobile_notification_pending"] = True
            raise amp.AlexapyLoginError("login")
        return [] if method == "get_alarms" else (404, None)

    read.side_effect = fail
    recover = AsyncMock(return_value=outcome != "refused")
    monkeypatch.setattr(amp, "async_recover_login", recover)
    await amp._run_mobile_notification_refresh(None, state, lambda: state, Mock())
    assert read.await_count == (1 if outcome == "refused" else 2)
    assert recover.await_count == (2 if outcome == "repeated_error" else 1)
    if outcome == "recovered":
        assert timer_read.await_count >= 1
        assert not state.get("mobile_notification_pending")


@pytest.mark.asyncio
async def test_mobile_recovery_refresh_does_not_read_legacy(monkeypatch):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    state["login_obj"] = SimpleNamespace(email="test@example.com")
    state["mobile_timer_hints"] = {KEY: (clock.now, "CREATE")}
    legacy = [{"type": "Reminder", "deviceSerialNumber": "echo"}]
    publish = Mock()
    hass = SimpleNamespace(async_create_task=asyncio.create_task)
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    timer = AsyncMock(
        side_effect=[
            (429, None),
            (200, {"id": TIMER_ID, "status": "ON", "triggerTime": deadline}),
        ]
    )
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    legacy_read = AsyncMock(return_value=None)
    monkeypatch.setattr(amp.AlexaAPI, "get_notifications", legacy_read, raising=False)
    monkeypatch.setattr(amp, "async_dispatcher_send", Mock())
    later = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", later)

    await amp.async_publish_notification_snapshot(
        hass,
        state,
        state["login_obj"],
        legacy,
        lambda: state,
        publish,
        read_started=10.0,
    )
    stamp = state["legacy_notification_timestamp"]
    clock.now += 65
    later.call_args.args[2](None)
    await state["mobile_notification_task"]
    assert timer.await_count == 2
    legacy_read.assert_not_awaited()
    assert state["legacy_notification_rows"] == legacy
    rows, timestamp = publish.call_args.args
    assert timestamp == stamp
    assert publish.call_args.kwargs == {"read_started": 10.0}
    assert rows[0] == legacy[0]
    assert rows[1]["id"] == TIMER_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("has_legacy", [False, True])
@pytest.mark.parametrize("load_fails", [False, True])
async def test_inventory_starts_saved_timer_recovery(
    monkeypatch, has_legacy, load_fails
):
    state = account()
    devices = state["devices"]["media_player"]
    phone = devices.pop("phone")
    login = state["login_obj"] = SimpleNamespace(email="test@example.com")
    hass = SimpleNamespace(async_create_task=asyncio.create_task)
    publish = Mock()
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    data = mobile.serialize_mobile_timer_ids({KEY: deadline})
    storage = SimpleNamespace(
        async_load=AsyncMock(return_value=data), async_save=AsyncMock()
    )
    if load_fails:
        storage.async_load.side_effect = [OSError(), data]
    monkeypatch.setattr(amp, "mobile_timer_store", Mock(return_value=storage))
    timer = AsyncMock(
        return_value=(200, {"id": TIMER_ID, "status": "ON", "triggerTime": deadline})
    )
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", timer, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    legacy_read = AsyncMock(return_value=None)
    monkeypatch.setattr(amp.AlexaAPI, "get_notifications", legacy_read, raising=False)
    monkeypatch.setattr(amp, "async_dispatcher_send", Mock())
    state["schedule_mobile_notification_refresh"] = lambda: (
        amp._schedule_mobile_notification_refresh(hass, state, lambda: state, publish)
    )
    if has_legacy:
        legacy = [{"type": "Reminder", "deviceSerialNumber": "echo"}]
        state["legacy_notification_rows"] = legacy
        state["legacy_notification_timestamp"] = amp.dt.utcnow()
        state["legacy_notification_read_started"] = 10.0
    await amp.async_load_mobile_timer_ids(hass, state, "entry")
    amp._schedule_mobile_inventory_recovery(state, set())
    assert "mobile_notification_task" not in state
    timer.assert_not_called()
    devices["phone"] = phone
    amp._schedule_mobile_inventory_recovery(state, {"phone"})
    await asyncio.wait_for(state["mobile_notification_task"], timeout=1)
    timer.assert_awaited_once_with(login, TIMER_ID)
    legacy_read.assert_not_called()
    assert state["mobile_timer_recovery"] == set()
    rows, stamp = publish.call_args.args
    assert publish.call_args.kwargs == {"read_started": 10.0 if has_legacy else 0.0}
    assert rows[-1]["id"] == TIMER_ID
    if has_legacy:
        assert rows[0] == legacy[0]
        assert stamp == state["legacy_notification_timestamp"]
    else:
        assert stamp is None
        assert "legacy_notification_timestamp" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("has_legacy", [False, True])
@pytest.mark.parametrize("backoff", [False, True])
async def test_inventory_initializes_alarms_without_saved_timers(
    monkeypatch, has_legacy, backoff
):
    state = account()
    login = state["login_obj"] = SimpleNamespace(email="test@example.com")
    hass = SimpleNamespace(async_create_task=asyncio.create_task)
    publish = Mock()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(mobile, "ZoneInfo", lambda _: timezone.utc)
    storage = SimpleNamespace(
        async_load=AsyncMock(return_value=mobile.serialize_mobile_timer_ids({})),
        async_save=AsyncMock(),
    )
    monkeypatch.setattr(amp, "mobile_timer_store", Mock(return_value=storage))
    alarm = {
        "alarmToken": "alarm",
        "endpointIds": [f"phone@{mobile.ANDROID_TYPE}"],
        "status": "ON",
        "trigger": {
            "scheduledTime": "2026-12-23T18:00:00",
            "timeZoneId": "UTC",
        },
    }
    get_alarms = AsyncMock(return_value=[alarm])
    get_timer = AsyncMock()
    legacy_read = AsyncMock(return_value=None)
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", get_alarms)
    monkeypatch.setattr(amp.AlexaAPI, "get_timer", get_timer)
    monkeypatch.setattr(amp.AlexaAPI, "get_notifications", legacy_read)
    state["schedule_mobile_notification_refresh"] = lambda: (
        amp._schedule_mobile_notification_refresh(hass, state, lambda: state, publish)
    )
    legacy = [{"type": "Reminder", "deviceSerialNumber": "echo"}]
    stamp = amp.dt.utcnow() if has_legacy else None
    if has_legacy:
        state["legacy_notification_rows"] = legacy
        state["legacy_notification_timestamp"] = stamp
        state["legacy_notification_read_started"] = 10.0
    await amp.async_load_mobile_timer_ids(hass, state, "entry")
    assert not state["mobile_timer_recovery"]
    # Inventory must not bypass an existing alarm retry deadline.
    if backoff:
        state["mobile_alarm_retry_at"] = 160.0
        amp._schedule_mobile_inventory_recovery(state, {"phone"})
        assert "mobile_notification_task" not in state
        get_alarms.assert_not_called()
        clock.now = 160.0
    amp._schedule_mobile_inventory_recovery(state, {"phone"})
    task = state["mobile_notification_task"]
    await asyncio.wait_for(task, timeout=1)
    get_alarms.assert_awaited_once_with(login)
    get_timer.assert_not_called()
    legacy_read.assert_not_called()
    assert state["mobile_alarm_observed"] == {"phone"}
    assert not state["mobile_alarm_retry_at"]
    rows, timestamp = publish.call_args.args
    assert rows[-1]["notificationIndex"] == "alarm"
    assert rows[-1]["deviceSerialNumber"] == "phone"
    assert rows[:-1] == (legacy if has_legacy else [])
    assert timestamp == stamp
    assert publish.call_args.kwargs == {"read_started": 10.0 if has_legacy else 0.0}
    # A successful initial snapshot does not trigger a new read on discovery.
    amp._schedule_mobile_inventory_recovery(state, {"phone"})
    assert state["mobile_notification_task"] is task
    get_alarms.assert_awaited_once_with(login)


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [False, True])
async def test_new_mobile_alarm_serial_requires_its_own_successful_read(
    monkeypatch, during_read
):
    state = account()
    devices = state["devices"]["media_player"]
    state["mobile_timer_store_loaded"] = True
    login = state["login_obj"] = SimpleNamespace(email="test@example.com")
    hass = SimpleNamespace(async_create_task=asyncio.create_task)
    publish = Mock()
    legacy = [{"type": "Reminder", "deviceSerialNumber": "echo"}]
    stamp = amp.dt.utcnow()
    state.update(
        legacy_notification_rows=legacy,
        legacy_notification_timestamp=stamp,
        legacy_notification_read_started=10.0,
    )
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    unsubscribe = Mock()
    later = Mock(return_value=unsubscribe)
    monkeypatch.setattr(amp, "async_call_later", later)
    monkeypatch.setattr(mobile, "ZoneInfo", lambda _: timezone.utc)
    first_started = asyncio.Event()
    release = asyncio.Event()
    alarm = {
        "alarmToken": "alarm",
        "endpointIds": [f"phone@{mobile.ANDROID_TYPE}"],
        "status": "ON",
        "trigger": {"scheduledTime": "2026-12-23T18:00:00", "timeZoneId": "UTC"},
    }
    responses = iter(([alarm], None, []))

    async def read_alarms(_login):
        response = next(responses)
        if response == [alarm]:
            first_started.set()
            await release.wait()
        return response

    get_alarms = AsyncMock(side_effect=read_alarms)
    legacy_read = AsyncMock(return_value=None)
    monkeypatch.setattr(amp.AlexaAPI, "get_alarms", get_alarms)
    monkeypatch.setattr(amp.AlexaAPI, "get_notifications", legacy_read)
    state["schedule_mobile_notification_refresh"] = lambda: (
        amp._schedule_mobile_notification_refresh(hass, state, lambda: state, publish)
    )
    amp._schedule_mobile_inventory_recovery(state, {"phone"})
    task = state["mobile_notification_task"]
    try:
        await asyncio.wait_for(first_started.wait(), timeout=1)
        if during_read:
            devices["phone2"] = devices["phone"].copy()
            assert not state.get("mobile_alarm_observed")
            amp._schedule_mobile_inventory_recovery(state, {"phone", "phone2"})
            assert state["mobile_notification_task"] is task
        release.set()
        await asyncio.wait_for(task, timeout=1)
        if not during_read:
            assert state["mobile_alarm_observed"] == {"phone"}
            devices["phone2"] = devices["phone"].copy()
            amp._schedule_mobile_inventory_recovery(state, {"phone", "phone2"})
            assert state["mobile_notification_task"] is not task
            await asyncio.wait_for(state["mobile_notification_task"], timeout=1)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert get_alarms.await_args_list == [call(login), call(login)]
    assert state["mobile_alarm_observed"] == {"phone"}
    rows, timestamp = publish.call_args.args
    assert rows[0] == legacy[0]
    assert rows[1]["deviceSerialNumber"] == "phone"
    assert timestamp == stamp
    assert state["mobile_alarm_retry_at"] == 160.0
    assert later.call_args.args[1] == 60.0

    task = state["mobile_notification_task"]
    clock.now = 159.0
    amp._schedule_mobile_inventory_recovery(state, {"phone", "phone2"})
    assert state["mobile_notification_task"] is task
    unsubscribe.assert_not_called()
    later.assert_called_once()
    clock.now = 160.0
    later.call_args.args[2](None)
    await asyncio.wait_for(state["mobile_notification_task"], timeout=1)
    assert get_alarms.await_args_list == [call(login)] * 3
    assert state["mobile_alarm_observed"] == {"phone", "phone2"}
    assert publish.call_args.args == (legacy, stamp)
    assert publish.call_args.kwargs == {"read_started": 10.0}
    legacy_read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("throttled", [False, True])
async def test_unattempted_timer_backlog_drains_before_hints_expire(
    monkeypatch, throttled
):
    state = account()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(amp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    ids = [f"{index:08d}-1234-1234-1234-123456789abc_TIMER" for index in range(13)]
    state["mobile_timer_hints"] = {
        ("phone", timer_id): (clock.now, "CREATE") for timer_id in reversed(ids)
    }
    deadline = (amp.dt.utcnow() + timedelta(minutes=10)).isoformat()
    requested = []

    async def lookup(_login, timer_id):
        requested.append(timer_id)
        if throttled and len(requested) == 1:
            return 429, None
        return 200, {"id": timer_id, "status": "ON", "triggerTime": deadline}

    monkeypatch.setattr(amp.AlexaAPI, "get_timer", lookup, raising=False)
    monkeypatch.setattr(
        amp.AlexaAPI, "get_alarms", AsyncMock(return_value=[]), raising=False
    )
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(amp, "async_call_later", schedule)
    mobile_refresh = Mock()
    state["schedule_mobile_notification_refresh"] = mobile_refresh

    async def refresh():
        return await amp.async_merge_mobile_notifications(
            None, state, SimpleNamespace(email="test@example.com"), [], lambda: state
        )

    await refresh()
    assert len(requested) == (1 if throttled else 4)
    assert schedule.call_args.args[1] == (60 if throttled else 1)
    if throttled:
        clock.now = 159.5
        await refresh()
        assert len(requested) == 1
        schedule.assert_called_once()
        assert state["mobile_timer_recovery_at"] == 160
    while state["mobile_timer_hints"]:
        action = schedule.call_args.args[2]
        clock.now = state["mobile_timer_recovery_at"]
        action(None)
        mobile_refresh.assert_called()
        await refresh()
        assert clock.now - 100 < 120
        if state["mobile_timer_hints"]:
            if throttled and len(state["mobile_timer_hints"]) == 1:
                assert schedule.call_args.args[1] == 165 - clock.now
            else:
                assert schedule.call_args.args[1] == 1
    assert set(requested) == set(ids)
    assert len(requested) == len(ids) + int(throttled)
    assert len(state["mobile_timer_rows"]) == len(ids)
