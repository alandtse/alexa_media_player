"""Regressions for account-wide Alexa voice activity and Last Called."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
import pytest

from custom_components.alexa_media import activity
from custom_components.alexa_media.activity import ActivityWorker
from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.last_called import (
    publish_activity,
    refresh_last_called,
)

EMAIL = "test@example.com"
NOW = 1_790_000_000_000
ECHO = "ECHO"
SONOS = "SONOS"
ORIGINAL_HISTORY = activity.AlexaAPI.get_customer_history_records
EQ = {"bass": 6, "midrange": 0, "treble": 0}
SONOS_VOLUME = {"volumeSetting": 13, "isMuted": False}


def record(serial, ts, summary, kind="GENERAL", response=None):
    """Build an AlexaPy-normalized history record."""
    return {
        "deviceSerialNumber": serial,
        "creationTimestamp": ts,
        "description": {"summary": summary},
        "utteranceType": kind,
        "alexaResponse": response,
    }


@pytest.fixture
def runtime(monkeypatch):
    """Exercise the real worker and publication with a fake account and Alexa API."""
    login = SimpleNamespace(
        email=EMAIL,
        status={"login_successful": True},
        close_requested=False,
        session=SimpleNamespace(closed=False),
    )
    account = {"login_obj": login}
    hass = Mock(data={DATA_ALEXAMEDIA: {"accounts": {EMAIL: account}}})
    hass.async_create_background_task.side_effect = (
        lambda coro, name: asyncio.create_task(coro, name=name)
    )
    monkeypatch.setattr(
        "custom_components.alexa_media.last_called.async_dispatcher_send", Mock()
    )
    history = AsyncMock(return_value=[])
    monkeypatch.setattr(activity.AlexaAPI, "get_customer_history_records", history)
    monkeypatch.setattr(activity, "LAST_CALLED_DEBOUNCE_S", 0)
    monkeypatch.setattr(activity, "LAST_CALLED_RETRY_DELAY_S", 0)
    monkeypatch.setattr(activity, "LAST_CALLED_SUCCESS_PACE_S", 0)

    async def publish(records, start):
        return await publish_activity(
            hass, account, login, records, start, {ECHO, SONOS}
        )

    worker = ActivityWorker(hass, account, login, AsyncMock(side_effect=publish))
    return SimpleNamespace(
        account=account, login=login, hass=hass, history=history, worker=worker
    )


def voice(runtime):
    """Read the command events in publication order."""
    return [
        call.args[1]
        for call in runtime.hass.bus.async_fire.call_args_list
        if call.args[0] == "alexa_media_voice_command"
    ]


@pytest.mark.parametrize(
    ("kind", "payload", "changed"),
    [
        ("volume", SONOS_VOLUME, {**SONOS_VOLUME, "volumeSetting": 14}),
        ("volume", SONOS_VOLUME, {**SONOS_VOLUME, "isMuted": True}),
        ("volume", SONOS_VOLUME, {**SONOS_VOLUME, "isMuted": 0}),
        ("volume", SONOS_VOLUME, {"volumeSetting": 13}),
        ("volume", {"volumeSetting": 13}, {"volumeSetting": 13, "isMuted": None}),
        ("equalizer", EQ, {**EQ, "bass": 7}),
        ("equalizer", EQ, {**EQ, "midrange": 1}),
        ("equalizer", EQ, {**EQ, "treble": 1}),
    ],
)
def test_first_unchanged_and_rejected_pushes(
    runtime, monkeypatch, kind, payload, changed
):
    """First and unchanged samples qualify independently and rejects update the cache."""
    worker = runtime.worker
    hint = Mock()
    monkeypatch.setattr(worker, "hint", hint)
    observe = getattr(worker, f"observe_{kind}")
    observe(SONOS, payload, NOW)
    assert hint.call_count == 1
    observe(SONOS, payload, NOW + 1)
    assert hint.call_count == 2
    observe(SONOS, changed, NOW + 2)
    assert hint.call_count == 2
    observe(SONOS, changed, NOW + 3)
    assert hint.call_count == 3
    observe(ECHO, changed, NOW + 4)
    assert hint.call_count == 4


@pytest.mark.parametrize("first", ["volume", "equalizer"])
@pytest.mark.parametrize(
    ("age", "pair_serial", "qualifies"),
    [(1.999, SONOS, True), (2, SONOS, False), (2.001, SONOS, False), (1, ECHO, False)],
)
def test_cross_push_window(runtime, monkeypatch, first, age, pair_serial, qualifies):
    """Check both push orders and pair against the last receipt, even a rejected push."""
    worker = runtime.worker
    clock = Mock()
    monkeypatch.setattr(activity, "time", clock)
    hint = Mock()
    monkeypatch.setattr(worker, "hint", hint)
    second = "equalizer" if first == "volume" else "volume"
    payloads = {"volume": SONOS_VOLUME, "equalizer": EQ}
    changes = {"volume": {"volumeSetting": 14}, "equalizer": {"bass": 7}}
    observe_first = getattr(worker, f"observe_{first}")
    observe_second = getattr(worker, f"observe_{second}")

    clock.monotonic.return_value = 10
    observe_first(pair_serial, payloads[first], NOW)
    observe_second(SONOS, payloads[second], NOW)
    clock.monotonic.return_value = 20
    hint.reset_mock()
    observe_first(pair_serial, {**payloads[first], **changes[first]}, NOW)
    hint.assert_not_called()
    clock.monotonic.return_value = 20 + age
    observe_second(SONOS, {**payloads[second], **changes[second]}, NOW)
    assert hint.call_count == int(qualifies)


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_volume_only_sonos_replay(runtime, monkeypatch, warm):
    """A first or unchanged Sonos volume push can discover its own voice record."""
    worker = runtime.worker
    clock = Mock()
    clock.monotonic.return_value = 10
    monkeypatch.setattr(activity, "time", clock)
    if warm:
        worker.observe_volume(SONOS, SONOS_VOLUME, NOW - 10_000)
        runtime.history.return_value = [record(SONOS, NOW - 10_000, "previous")]
        await worker.task
        runtime.history.reset_mock()
    clock.monotonic.return_value = 20
    runtime.history.return_value = [record(SONOS, NOW, "check the washing")]
    worker.observe_volume(SONOS, SONOS_VOLUME, NOW)
    await worker.task
    runtime.history.assert_awaited_once_with(
        runtime.login, start_time=NOW - 60_000, max_record_size=10
    )
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert voice(runtime)[-1]["summary"] == "check the washing"


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [NOW + 61_000, None])
async def test_envelope_and_receipt_history_anchors(runtime, monkeypatch, envelope):
    """Isolate how a future-skewed envelope affects the existing history anchor."""
    clock = Mock()
    clock.monotonic.return_value = 10
    clock.time.return_value = NOW / 1000
    monkeypatch.setattr(activity, "time", clock)
    runtime.history.return_value = [record(SONOS, NOW, "check the washing")]
    runtime.worker.observe_volume(SONOS, SONOS_VOLUME, envelope)
    await runtime.worker.task
    start = (envelope or NOW) - 60_000
    assert runtime.history.await_count == (3 if envelope else 1)
    assert {call.kwargs["start_time"] for call in runtime.history.await_args_list} == {
        start
    }
    assert [item["serial"] for item in voice(runtime)] == ([] if envelope else [SONOS])


@pytest.mark.asyncio
async def test_snapshot_retires_two_device_hints_after_one_match(runtime):
    """The second hinted device can become visible after the successful snapshot retires."""
    worker = runtime.worker
    first = record(ECHO, NOW, "first")
    delayed = record(SONOS, NOW + 1, "delayed")
    runtime.history.side_effect = [[first], [first, delayed]]
    worker.observe_equalizer(ECHO, EQ, NOW)
    worker.observe_volume(SONOS, SONOS_VOLUME, NOW + 1)
    await worker.task
    runtime.history.assert_awaited_once()
    assert worker.pending is None
    assert [item["serial"] for item in voice(runtime)] == [ECHO]


@pytest.mark.asyncio
async def test_unhinted_sonos_beats_nearby_echo_arbitration(runtime, monkeypatch):
    """A qualifying Echo burst triggers account history, including Alexa+ transcripts."""
    worker = runtime.worker
    # Establish a different prior volume without adding a hint to this burst.
    with monkeypatch.context() as setup:
        setup.setattr(worker, "hint", Mock())
        worker.observe_volume(SONOS, {**SONOS_VOLUME, "volumeSetting": 12}, NOW - 1)
    worker.observe_volume(SONOS, SONOS_VOLUME, NOW)
    assert worker.task is None
    worker.observe_equalizer(ECHO, EQ, NOW + 20)
    worker.observe_volume(ECHO, SONOS_VOLUME, NOW + 50)
    runtime.history.return_value = [
        record(ECHO, NOW + 1, "nearby device", "DEVICE_ARBITRATION"),
        record(SONOS, str(NOW), "  lights on ", "NO_TEXT_OR_AUDIO_STORED", " OK "),
        record("EXCLUDED", NOW + 2, "excluded device"),
    ]
    await worker.task
    runtime.history.assert_awaited_once_with(
        runtime.login, start_time=NOW + 20 - 60_000, max_record_size=10
    )
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert voice(runtime) == [
        {
            "serial": SONOS,
            "timestamp": NOW,
            "summary": "lights on",
            "response": "OK",
            "entity_id": None,
        }
    ]


@pytest.mark.asyncio
async def test_delayed_activity_duplicates_and_successive_same_device(runtime):
    """Retry a late page, emit all new commands in order and keep Late Last Called monotonic."""
    worker = runtime.worker
    older = record(ECHO, NOW - 9_000, "late")
    first = record(SONOS, NOW, "first")
    second = record(SONOS, NOW + 100, "second")
    runtime.history.side_effect = [[], [second, first, second], [older, second]]
    worker.hint(NOW)
    await worker.task
    assert runtime.history.await_count == 2
    worker.hint(NOW + 200)
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["first", "second", "late"]
    assert runtime.account["last_called"]["timestamp"] == NOW + 100


@pytest.mark.asyncio
@pytest.mark.parametrize("next_device", [None, ECHO, SONOS])
async def test_post_publication_hint_can_precede_delayed_activity(runtime, next_device):
    """A duplicate-only page cannot distinguish a trailing hint from a new command."""
    worker = runtime.worker
    first = record(ECHO, NOW, "first")
    followup = NOW + 5_800
    arbitration = record(ECHO, followup, "nearby device", "DEVICE_ARBITRATION")
    last_page = [first, arbitration]
    if next_device is not None:
        last_page.append(record(next_device, followup + 80, "second"))
    runtime.history.side_effect = [[first], [first], [first, arbitration], last_page]

    worker.observe_equalizer(ECHO, EQ, NOW - 30)
    worker.observe_volume(ECHO, SONOS_VOLUME, NOW - 20)
    worker.observe_equalizer(ECHO, EQ, NOW + 10)
    await worker.task
    assert runtime.history.await_count == 1
    assert runtime.account["last_called"]["timestamp"] == NOW

    worker.observe_equalizer(ECHO, EQ, followup)
    await worker.task

    assert runtime.history.await_count == 4
    assert worker.pending is None
    assert [
        call.kwargs["start_time"] for call in runtime.history.await_args_list[1:]
    ] == [followup - 60_000] * 3
    assert [(event["serial"], event["summary"]) for event in voice(runtime)] == (
        [(ECHO, "first")]
        if next_device is None
        else [(ECHO, "first"), (next_device, "second")]
    )
    assert runtime.account["last_called"]["timestamp"] == (
        NOW if next_device is None else followup + 80
    )


@pytest.mark.asyncio
async def test_false_hint_is_exhausted_and_next_burst_has_its_own_window(runtime):
    """Malformed, stale and non-command records cannot satisfy a burst."""
    worker = runtime.worker
    runtime.history.return_value = [
        None,
        record(ECHO, NOW - 60_001, "stale"),
        record(ECHO, NOW, "wake", "WAKE_WORD_ONLY"),
        record(ECHO, NOW, "timeout", "ASR_TIMEOUT"),
        record(ECHO, NOW, "?!"),
        record(ECHO, "bad timestamp", "bad"),
        {"deviceSerialNumber": ECHO, "description": ["invalid"]},
    ]
    worker.hint(NOW)
    await worker.task
    assert worker.pending is None
    assert runtime.history.await_count == 3
    assert not voice(runtime)
    assert "last_called" not in runtime.account

    later = NOW + 600_000
    runtime.history.return_value = [record(SONOS, later, "new")]
    worker.hint(later)
    await worker.task
    assert runtime.history.await_args.kwargs["start_time"] == later - 60_000
    assert [item["summary"] for item in voice(runtime)] == ["new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["request", "publication", "retry", "pacing"])
async def test_new_hints_survive_inflight_worker(runtime, monkeypatch, during):
    """A later arrival is consumed by a subsequent probe without a lost wakeup."""
    worker = runtime.worker
    history = runtime.history
    next_hint = NOW + 1_000
    first = record(SONOS, NOW, "first")
    second = record(ECHO, next_hint, "second")
    publish = worker.publish.side_effect
    paused = asyncio.Event()
    release = asyncio.Event()
    real_sleep = asyncio.sleep

    async def read(*args, **kwargs):
        if during == "request" and history.await_count == 1:
            paused.set()
            await release.wait()
        if during == "retry":
            if history.await_count == 1:
                return []
            if history.await_count == 2:
                return [first]
            return [first, second]
        return [first] if history.await_count == 1 else [first, second]

    async def publish_and_pause(records, start):
        if during == "publication" and worker.publish.await_count == 1:
            paused.set()
            await release.wait()
        result = await publish(records, start)
        if during == "pacing" and worker.publish.await_count == 1:
            worker.hint(next_hint)
        return result

    async def sleep(delay):
        if delay > 0:
            paused.set()
            await release.wait()
        await real_sleep(0)

    if during == "pacing":
        monkeypatch.setattr(activity, "LAST_CALLED_SUCCESS_PACE_S", 4)
    if during == "retry":
        monkeypatch.setattr(activity, "LAST_CALLED_RETRY_DELAY_S", 4)
    if during in ("retry", "pacing"):
        monkeypatch.setattr(
            activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
        )
    history.side_effect = read
    worker.publish.side_effect = publish_and_pause
    worker.hint(NOW)
    task = worker.task
    try:
        await asyncio.wait_for(paused.wait(), 2)
        worker.hint(next_hint + 100)
        worker.hint(next_hint)
        assert worker.task is task
    finally:
        release.set()
        await task
    assert history.await_count == (3 if during == "retry" else 2)
    assert history.await_args.kwargs["start_time"] == next_hint - 60_000
    assert [item["summary"] for item in voice(runtime)] == ["first", "second"]
    assert [item["serial"] for item in voice(runtime)] == [SONOS, ECHO]
    assert runtime.account["last_called"]["serialNumber"] == ECHO


@pytest.mark.asyncio
async def test_forced_and_automatic_history_paths_with_pending_hint(
    runtime, monkeypatch
):
    """Startup and polling establish a replay floor, while a force leaves the burst alone."""
    worker = runtime.worker
    direct = AsyncMock(
        side_effect=[
            {"serialNumber": ECHO, "timestamp": NOW - 10, "summary": "startup"},
            {"serialNumber": ECHO, "timestamp": NOW, "summary": "polled"},
            {"serialNumber": SONOS, "timestamp": NOW + 20, "summary": "latest"},
        ]
    )
    monkeypatch.setattr(activity.AlexaAPI, "get_last_device_serial", direct)
    for _ in range(2):
        await refresh_last_called(runtime.hass, runtime.login, EMAIL)
    worker.hint(NOW)
    await refresh_last_called(runtime.hass, runtime.login, EMAIL, force=True)
    runtime.history.assert_not_awaited()
    assert worker.pending == NOW
    assert runtime.account["activity_floor"] == NOW
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert runtime.account["last_called"]["timestamp"] == NOW + 20
    assert runtime.account["last_called"]["summary"] == "latest"
    assert not voice(runtime)
    runtime.history.return_value = [
        record(ECHO, NOW, "polled"),
        record(SONOS, NOW + 10, "still eligible"),
        record(SONOS, NOW + 20, "latest"),
    ]
    await worker.task
    assert direct.await_count == 3
    assert all(
        call.args == (runtime.login,) and not call.kwargs
        for call in direct.await_args_list
    )
    assert [item["summary"] for item in voice(runtime)] == ["still eligible", "latest"]


@pytest.mark.asyncio
async def test_late_near_timestamp_on_same_device_does_not_roll_back_last_called(
    runtime,
):
    """Keep distinct RVH records without letting a delayed one replace Last Called."""
    worker = runtime.worker
    newer = record(ECHO, NOW, "what time is it", response="The time is 5:00 a.m.")
    older = record(ECHO, NOW - 116, "what time is it", response="It's 05:00 AM")
    runtime.history.side_effect = [[newer], [older, newer]]

    worker.hint(NOW)
    await worker.task
    worker.hint(NOW + 37_000)
    await worker.task

    assert [(event["timestamp"], event["response"]) for event in voice(runtime)] == [
        (NOW, "The time is 5:00 a.m."),
        (NOW - 116, "It's 05:00 AM"),
    ]
    assert runtime.account["last_called"]["timestamp"] == NOW
    assert runtime.account["last_called"]["response"] == "The time is 5:00 a.m."


@pytest.mark.asyncio
async def test_probe_waiting_for_account_lock_respects_force_429(runtime, monkeypatch):
    """The throttle deadline becomes visible before a waiting probe can read."""
    started, release, cooldown = asyncio.Event(), asyncio.Event(), asyncio.Event()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    real_sleep = asyncio.sleep

    async def sleep(delay):
        if delay > 0:
            cooldown.set()
            await release_backoff.wait()
        await real_sleep(0)

    async def read_direct(*args):
        started.set()
        await release.wait()
        raise AlexapyTooManyRequestsError

    release_backoff = asyncio.Event()
    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    monkeypatch.setattr(activity.AlexaAPI, "get_last_device_serial", read_direct)
    forced = asyncio.create_task(
        refresh_last_called(runtime.hass, runtime.login, EMAIL, force=True)
    )
    await asyncio.wait_for(started.wait(), 2)
    runtime.worker.hint(NOW)
    await real_sleep(0)
    await real_sleep(0)
    await real_sleep(0)
    try:
        release.set()
        await forced
        await asyncio.wait_for(cooldown.wait(), 2)
        runtime.history.assert_not_awaited()
        assert runtime.account["last_called_api_lock"].locked() is False
        clock.monotonic.return_value = runtime.account["activity_backoff_until"]
        runtime.history.return_value = [record(SONOS, NOW, "after cooldown")]
    finally:
        release.set()
        release_backoff.set()
        await runtime.worker.task
        await forced
    runtime.history.assert_awaited_once()
    assert runtime.account["last_called"]["serialNumber"] == SONOS


@pytest.mark.asyncio
async def test_connection_failure_preserves_state_and_later_read_recovers(
    runtime, monkeypatch
):
    """Retry a transient failure after connection backoff."""
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    existing = {"serialNumber": ECHO, "timestamp": NOW - 1, "summary": "previous"}
    runtime.account["last_called"] = existing

    async def sleep(delay):
        assert runtime.account["last_called"] == existing
        clock.monotonic.return_value += delay

    runtime.history.side_effect = [
        AlexapyConnectionError,
        [record(SONOS, NOW, "recovered")],
    ]
    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    runtime.worker.hint(NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 2
    assert runtime.account["last_called"]["serialNumber"] == SONOS


@pytest.mark.asyncio
async def test_alexapy_one_page_defaults_and_normalizes_alexa_plus(
    runtime, monkeypatch
):
    """Exercise AlexaPy 1.40.0's pagination boundary and transcript normalization."""
    page = AsyncMock(
        return_value={
            "encodedRequestToken": "more",
            "customerHistoryRecords": [
                {
                    "recordKey": f"record#customer#type#{SONOS}",
                    "timestamp": NOW,
                    "utteranceType": "NO_TEXT_OR_AUDIO_STORED",
                    "voiceHistoryRecordItems": [
                        {
                            "recordItemType": "ASR_REPLACEMENT_TEXT",
                            "transcriptText": "Alexa, lights",
                        },
                        {
                            "recordItemType": "TTS_REPLACEMENT_TEXT",
                            "transcriptText": "Okay",
                        },
                    ],
                }
            ],
        }
    )
    monkeypatch.setattr(
        activity.AlexaAPI, "get_customer_history_records", ORIGINAL_HISTORY
    )
    monkeypatch.setattr(
        activity.AlexaAPI, "_customer_history_headers", AsyncMock(return_value={})
    )
    monkeypatch.setattr(activity.AlexaAPI, "_request_customer_history_page", page)
    monkeypatch.setattr(
        activity.AlexaAPI, "find_wake_word", AsyncMock(return_value="Alexa")
    )
    before = int((time.time() + 86_400) * 1000)
    runtime.worker.hint(NOW)
    await runtime.worker.task
    after = int((time.time() + 86_400) * 1000)
    page.assert_awaited_once()
    login, start, end, size, token, headers = page.await_args.args
    assert login is runtime.login
    assert start == NOW - 60_000
    assert before <= end <= after
    assert (size, token, headers) == (10, None, {})
    assert voice(runtime)[0]["summary"] == "lights"
    assert voice(runtime)[0]["response"] == "Okay"


@pytest.mark.asyncio
async def test_stalled_history_read_does_not_strand_later_hint(runtime, monkeypatch):
    """Bound the history lock owner even when AlexaPy never returns."""
    worker = runtime.worker
    entered = asyncio.Event()
    blocked = asyncio.Event()
    later = NOW + 90_000

    async def read(*args, **kwargs):
        if runtime.history.await_count == 1:
            entered.set()
            await blocked.wait()
        if kwargs["start_time"] == later - 60_000:
            return [record(ECHO, later, "after stall")]
        return []

    monkeypatch.setattr(activity, "_HISTORY_REQUEST_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(activity, "LAST_CALLED_CONN_BACKOFF_S", 0)
    runtime.history.side_effect = read
    worker.hint(NOW)
    task = worker.task
    try:
        await asyncio.wait_for(entered.wait(), 1)
        worker.hint(later)
        await asyncio.wait_for(asyncio.shield(task), 1)
    finally:
        blocked.set()
        await task
    assert [item["summary"] for item in voice(runtime)] == ["after stall"]


@pytest.mark.asyncio
async def test_cancelled_activity_task_allows_new_cycle(runtime):
    """A cancelled worker must not prevent future qualified hints from probing."""
    worker = runtime.worker
    worker.hint(NOW)
    old_task = worker.task
    old_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old_task

    later = NOW + 90_000
    runtime.history.return_value = [record(SONOS, later, "after cancellation")]
    worker.hint(later)
    assert worker.task is not old_task
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["after cancellation"]


@pytest.mark.asyncio
async def test_activity_resumes_after_authentication_recovers(runtime, monkeypatch):
    """An auth failure retires its burst and a later hint starts a fresh cycle."""
    worker = runtime.worker
    report = Mock()
    monkeypatch.setattr(activity, "report_relogin_required", report)
    monkeypatch.setattr(activity, "LAST_CALLED_LOGIN_BACKOFF_S", 0)
    runtime.history.side_effect = activity.AlexapyLoginError("expired")
    worker.hint(NOW)
    await worker.task
    report.assert_called_once_with(runtime.hass, runtime.login, EMAIL)
    assert worker.pending is None

    later = NOW + 90_000
    runtime.history.side_effect = None
    runtime.history.return_value = [record(ECHO, later, "after relogin")]
    worker.hint(later)
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["after relogin"]
