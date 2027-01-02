"""Regressions for Alexa push acquisition and Last Called publication."""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError
import pytest
from runtime_test_helpers import install_account, remove_account

from custom_components import alexa_media
from custom_components.alexa_media import activity, last_called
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
CUSTOMER = "test-profile"
ORIGINAL_HISTORY = activity.AlexaAPI.get_customer_history_records
ORIGINAL_DIRECT = activity.AlexaAPI.get_last_device_serial
EQ = {"bass": 6, "midrange": 0, "treble": 0}
SONOS_VOLUME = {"volumeSetting": 13, "isMuted": False}


def record(serial, ts, summary, kind="GENERAL", response=None):
    """Build an AlexaPy-normalized history record."""
    return {
        "deviceSerialNumber": serial,
        "recordKey": f"test#{ts}#type#{serial}",
        "customerId": CUSTOMER,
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
    hass = MagicMock(data={DATA_ALEXAMEDIA: {}})
    account = install_account(hass, EMAIL, {"login_obj": login})
    hass.async_create_background_task.side_effect = (
        lambda coro, name: asyncio.create_task(coro, name=name)
    )
    monkeypatch.setattr(
        "custom_components.alexa_media.last_called.async_dispatcher_send", Mock()
    )
    history = AsyncMock(return_value=[])
    direct = AsyncMock(return_value=[])

    monkeypatch.setattr(activity.AlexaAPI, "get_customer_history_records", history)
    monkeypatch.setattr(activity.AlexaAPI, "get_last_device_serial", direct)
    monkeypatch.setattr(activity, "ACTIVITY_INITIAL_INTERVAL", 0)

    clock = Mock(wraps=time)
    clock.time.return_value = NOW / 1000
    monkeypatch.setattr(activity, "time", clock)

    update_dnd = AsyncMock()

    async def publish(records):
        return await publish_activity(hass, account, login, records, update_dnd)

    worker = ActivityWorker(hass, account, login, AsyncMock(side_effect=publish))
    return SimpleNamespace(
        account=account,
        login=login,
        hass=hass,
        history=history,
        worker=worker,
        update_dnd=update_dnd,
        direct=direct,
    )


def queue(worker, serial, timestamp, customer=CUSTOMER):
    """Inject a synthetic local receipt time, independently of retry pacing."""
    activity.time.time.return_value = timestamp / 1000
    worker.hint(serial, customer, "test")


def observe(push, serial, payload, receipt):
    """Send a push at a fixed local time."""
    activity.time.time.return_value = receipt / 1000
    push(serial, {**payload, "destinationUserId": CUSTOMER})


def voice(runtime):
    """Read the command events in publication order."""
    return [
        call.args[1]
        for call in runtime.hass.bus.async_fire.call_args_list
        if call.args[0] == "alexa_media_voice_command"
    ]


async def test_activity_diagnostics_redact_and_distinguish_decisions(runtime, caplog):
    serial = "PRIVATE_DEVICE_012345"
    transcript = "private transcript"
    response = "private response"
    unknown = "private unknown type"
    records = [
        record(serial, NOW, transcript, response=response),
        record(serial, NOW + 1, transcript, "ROUTINES_3P"),
        record(serial, NOW + 2, transcript, "ASR_TIMEOUT"),
        record(serial, NOW + 3, transcript, unknown),
        record(serial, NOW + 4, "", "GENERAL"),
        record("UNMATCHED_DEVICE_6789", NOW + 5, transcript),
        None,
    ]
    runtime.history.return_value = records
    with caplog.at_level(logging.DEBUG, logger="custom_components.alexa_media"):
        queue(runtime.worker, serial, NOW)
        await runtime.worker.task
        # Replay the same eligible rows, then a delayed older voice record.
        await runtime.worker.publish(records[:2])
        await runtime.worker.publish([record(serial, NOW - 1, transcript)])

    log = caplog.text
    assert "type=GENERAL eligibility=eligible hint_matches=1" in log
    assert "type=ROUTINES_3P eligibility=eligible hint_matches=1" in log
    assert "type=ASR_TIMEOUT eligibility=unsupported_utterance_type" in log
    assert "type=UNKNOWN eligibility=unsupported_utterance_type" in log
    assert "eligibility=invalid_summary" in log
    assert "eligibility=malformed_record hint_matches=0" in log
    assert "type=GENERAL eligibility=eligible hint_matches=0" in log
    assert "Activity publication rejected" in log
    assert "Activity publication deduplicated" in log
    assert "Published alexa_media_activity:" in log
    assert "Published alexa_media_voice_command:" in log
    assert "Published alexa_media_last_active_event:" in log
    assert "Last Called unchanged:" in log
    assert "Last Active unchanged:" in log
    assert "first_publication_attempt=1 clean=True timing_sample=True" in log
    assert [event["timestamp"] for event in voice(runtime)] == [NOW, NOW - 1]
    assert runtime.account["last_called"]["timestamp"] == NOW
    assert runtime.account["last_active"]["timestamp"] == NOW + 1
    for value in (
        serial,
        transcript,
        response,
        unknown,
        EMAIL,
        CUSTOMER,
        records[0]["recordKey"],
    ):
        assert value not in log


async def test_activity_diagnostics_report_exhaustion(runtime, caplog):
    with caplog.at_level(
        logging.DEBUG, logger="custom_components.alexa_media.activity"
    ):
        queue(runtime.worker, ECHO, NOW)
        await runtime.worker.task
    assert "Activity retry exhausted: outcome=miss misses=3 retiring=1" in caplog.text
    assert (
        "attempts=3 first_publication_attempt=None clean=False timing_sample=False"
        in caplog.text
    )
    assert not runtime.hass.bus.async_fire.called


def test_adaptive_interval_bounds_and_streak():
    timing = activity.ActivityTiming(3.0)
    assert [timing.record_success(1) for _ in range(5)] == [False] * 4 + [True]
    assert (timing.interval, timing.previous_interval) == (2.75, 3.0)
    assert timing.last_adjustment_reason == "five consecutive first-probe successes"
    timing.record_success(1)
    assert timing.record_success(2)
    assert (timing.interval, timing.first_probe_successes) == (3.0, 0)
    assert timing.record_success(3)
    assert timing.interval == 3.5
    for _ in range(6):
        timing.record_success(3)
    assert (timing.interval, timing.previous_interval) == (5.0, 4.5)
    for _ in range(85):
        timing.record_success(1)
    assert (timing.interval, timing.previous_interval) == (1.0, 1.25)


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"interval": True},
        {"interval": "4"},
        {"interval": float("nan")},
        {"interval": 5.1},
        {"interval": 0.99},
    ],
)
def test_invalid_activity_timing_uses_default(data):
    timing = activity.ActivityTiming.from_storage(data)
    assert timing == activity.ActivityTiming(activity.ACTIVITY_INITIAL_INTERVAL)


async def test_activity_timing_storage_round_trip(hass):
    account = {}
    await activity.async_load_activity_timing(hass, account, "first")
    timing = account["activity_timing"]
    assert timing.interval == 3
    assert timing.record_success(3)
    timing.record_success(1)
    await account["activity_timing_store"].async_save(timing.storage_data())
    assert timing.first_probe_successes == 1
    restored = {}
    await activity.async_load_activity_timing(hass, restored, "first")
    assert restored["activity_timing"] == activity.ActivityTiming(
        3.5, previous_interval=3.0, last_adjustment_reason="third-probe success"
    )
    other = {}
    await activity.async_load_activity_timing(hass, other, "second")
    assert other["activity_timing"].interval == 3
    await activity.activity_timing_store(hass, "first").async_remove()
    removed = {}
    await activity.async_load_activity_timing(hass, removed, "first")
    assert removed["activity_timing"].interval == 3


@pytest.fixture
def adaptive_clock(runtime, monkeypatch):
    runtime.worker.timing.interval = 3.0
    clock = activity.time
    clock.monotonic.return_value = 100.0
    delays = []

    async def sleep(delay):
        delays.append(delay)
        clock.monotonic.return_value += delay

    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    return delays


@pytest.mark.parametrize(("attempt", "expected"), [(2, 3.25), (3, 3.5)])
async def test_adaptive_cycle_snapshots_interval(
    runtime, adaptive_clock, caplog, attempt, expected
):
    worker = runtime.worker
    worker.timing.first_probe_successes = 3
    runtime.history.side_effect = [[]] * (attempt - 1) + [[record(ECHO, NOW, "voice")]]
    with caplog.at_level("INFO"):
        queue(worker, ECHO, NOW)
        await worker.task
    assert adaptive_clock == [3.0] * attempt
    assert worker.timing.interval == expected
    assert worker.timing.first_probe_successes == 0
    assert f"3.00 -> {expected:.2f} s" in caplog.text

    runtime.history.side_effect = None
    runtime.history.return_value = [record(ECHO, NOW + 1000, "next")]
    queue(worker, ECHO, NOW + 1000)
    await worker.task
    assert adaptive_clock[-1] == expected


async def test_adaptive_persists_only_interval_changes(runtime, adaptive_clock):
    store = runtime.account["activity_timing_store"] = SimpleNamespace(
        async_save=AsyncMock()
    )
    for n in range(5):
        ts = NOW + n * 1000
        runtime.history.return_value = [record(ECHO, ts, "voice")]
        queue(runtime.worker, ECHO, ts)
        await runtime.worker.task
        assert store.async_save.await_count == int(n == 4)
    store.async_save.assert_awaited_once_with(
        {
            "interval": 2.75,
            "previous_interval": 3.0,
            "last_adjustment_reason": "five consecutive first-probe successes",
        }
    )


@pytest.mark.parametrize(
    "outcome",
    ["exhausted", "ineligible", "wake", "failure", "limited", "distinct", "ulc"],
)
async def test_adaptive_ignores_uncertain_cycles(runtime, adaptive_clock, outcome):
    worker = runtime.worker
    timing = worker.timing
    timing.first_probe_successes = 4
    voice_record = record(ECHO, NOW, "voice")
    if outcome == "ineligible":
        runtime.history.return_value = [record(ECHO, NOW, "timeout", "ASR_TIMEOUT")]
    elif outcome == "wake":
        runtime.history.return_value = [record(ECHO, NOW, "wake", "WAKE_WORD_ONLY")]
    elif outcome == "failure":
        runtime.history.side_effect = [AlexapyConnectionError, [voice_record]]
    elif outcome == "limited":
        runtime.history.side_effect = [AlexapyTooManyRequestsError, [voice_record]]
    elif outcome == "distinct":

        async def read(*args, **kwargs):
            queue(worker, SONOS, NOW + 1)
            return [record(SONOS, NOW + 1, "other"), voice_record]

        runtime.history.side_effect = read
    elif outcome == "ulc":
        runtime.direct.return_value = {
            "serialNumber": ECHO,
            "timestamp": NOW,
            "summary": "voice",
        }
        await refresh_last_called(runtime.hass, runtime.login, EMAIL)
        runtime.history.assert_not_awaited()

    if outcome != "ulc":
        queue(worker, ECHO, NOW)
        await worker.task

    assert (timing.interval, timing.first_probe_successes) == (3.0, 4)
    assert timing.last_adjustment_reason is None
    expected_reads = {
        "exhausted": 3,
        "ineligible": 1,
        "wake": 6,
        "failure": 2,
        "limited": 2,
        "distinct": 1,
        "ulc": 0,
    }
    assert runtime.history.await_count == expected_reads[outcome]


async def test_adaptive_ignores_read_waiting_behind_ulc(runtime):
    worker = runtime.worker
    worker.timing.first_probe_successes = 4
    entered, release = asyncio.Event(), asyncio.Event()

    async def direct(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"serialNumber": ECHO, "timestamp": NOW, "summary": "manual"}

    runtime.direct.side_effect = direct
    runtime.history.return_value = [record(SONOS, NOW + 1, "voice")]
    request = asyncio.create_task(
        refresh_last_called(runtime.hass, runtime.login, EMAIL)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        queue(worker, SONOS, NOW + 1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not worker.cycle_clean
        runtime.history.assert_not_awaited()
    finally:
        release.set()
        await request
        if worker.task is not None:
            await worker.task

    assert [event["serial"] for event in voice(runtime)] == [SONOS]
    assert worker.timing.first_probe_successes == 4


async def test_fifth_clean_first_read_changes_next_cycle_and_notifies(
    runtime, adaptive_clock
):
    worker = runtime.worker
    notify = Mock()
    runtime.account["activity_timing_listeners"] = {notify}
    for i in range(6):
        timestamp = NOW + i * 1000
        runtime.history.return_value = [record(ECHO, timestamp, "voice")]
        queue(worker, ECHO, timestamp)
        await worker.task

    assert adaptive_clock == [3.0] * 5 + [2.75]
    assert worker.timing.first_probe_successes == 1
    assert notify.call_count == 6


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
    observer = getattr(worker, f"observe_{kind}")
    observe(observer, SONOS, payload, NOW)
    assert hint.call_count == 1
    observe(observer, SONOS, payload, NOW + 1)
    assert hint.call_count == 2
    observe(observer, SONOS, changed, NOW + 2)
    assert hint.call_count == 2
    observe(observer, SONOS, changed, NOW + 3)
    assert hint.call_count == 3
    observe(observer, ECHO, changed, NOW + 4)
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
    observe(observe_first, pair_serial, payloads[first], NOW)
    observe(observe_second, SONOS, payloads[second], NOW)
    clock.monotonic.return_value = 20
    hint.reset_mock()
    observe(observe_first, pair_serial, {**payloads[first], **changes[first]}, NOW)
    hint.assert_not_called()
    clock.monotonic.return_value = 20 + age
    observe(observe_second, SONOS, {**payloads[second], **changes[second]}, NOW)
    assert hint.call_count == int(qualifies)


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_volume_only_sonos_replay(runtime, monkeypatch, warm):
    """A first or unchanged Sonos volume push can discover its own voice record."""
    worker = runtime.worker
    clock = Mock()
    clock.monotonic.return_value = 10
    clock.time.return_value = NOW / 1000
    monkeypatch.setattr(activity, "time", clock)
    if warm:
        observe(worker.observe_volume, SONOS, SONOS_VOLUME, NOW - 10_000)
        runtime.history.return_value = [record(SONOS, NOW - 10_000, "previous")]
        await worker.task
        runtime.history.reset_mock()
    clock.monotonic.return_value = 20
    runtime.history.return_value = [record(SONOS, NOW, "check the washing")]
    observe(worker.observe_volume, SONOS, SONOS_VOLUME, NOW)
    await worker.task
    runtime.history.assert_awaited_once_with(
        runtime.login, start_time=NOW - 60_000, max_record_size=10, retry_on_429=False
    )
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert voice(runtime)[-1]["summary"] == "check the washing"


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [NOW + 61_000, None])
async def test_envelope_and_receipt_history_anchors(runtime, monkeypatch, envelope):
    """A future-skewed envelope cannot move the receipt-time history anchor."""
    clock = Mock()
    clock.monotonic.return_value = 10
    clock.time.return_value = NOW / 1000
    monkeypatch.setattr(activity, "time", clock)
    runtime.history.return_value = [record(SONOS, NOW, "check the washing")]
    observe(
        runtime.worker.observe_volume,
        SONOS,
        {**SONOS_VOLUME, "timeStamp": envelope},
        NOW,
    )
    await runtime.worker.task
    start = NOW - 60_000
    assert runtime.history.await_count == 1
    assert {call.kwargs["start_time"] for call in runtime.history.await_args_list} == {
        start
    }
    assert [item["serial"] for item in voice(runtime)] == [SONOS]


@pytest.mark.asyncio
async def test_unresolved_device_retries_after_other_device_matches(runtime):
    """Retire the Echo and continue polling for the independently hinted Sonos."""
    worker = runtime.worker
    first = record(ECHO, NOW, "first")
    delayed = record(SONOS, NOW + 1, "delayed")
    runtime.history.side_effect = [[first], [first, delayed]]
    observe(worker.observe_equalizer, ECHO, EQ, NOW)
    observe(worker.observe_volume, SONOS, SONOS_VOLUME, NOW + 1)
    await worker.task
    assert runtime.history.await_count == 2
    assert not worker.pending
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


@pytest.mark.asyncio
async def test_unhinted_sonos_cannot_match_echo_arbitration(runtime):
    """An unhinted device cannot resolve another device's arbitration hint."""
    worker = runtime.worker
    observe(worker.observe_equalizer, ECHO, EQ, NOW)
    runtime.history.return_value = [
        record(ECHO, NOW + 1, "nearby device", "DEVICE_ARBITRATION"),
        record(SONOS, str(NOW), "lights on", "NO_TEXT_OR_AUDIO_STORED"),
    ]
    await worker.task
    runtime.history.assert_awaited_once()
    assert worker.watermarks == {ECHO: NOW + 1}
    assert not voice(runtime)
    assert runtime.account.get("last_called") is None


@pytest.mark.asyncio
async def test_delayed_activity_duplicates_and_successive_same_device(runtime):
    """Pick the newest command within a page, then apply a later selection."""
    worker = runtime.worker
    older = record(ECHO, NOW - 9_000, "late")
    first = record(SONOS, NOW, "first")
    second = record(SONOS, NOW + 100, "second")
    runtime.history.side_effect = [[], [second, first, second], [older, second]]
    queue(worker, SONOS, NOW)
    await worker.task
    assert runtime.history.await_count == 2
    assert runtime.account["last_called"]["timestamp"] == NOW + 100
    queue(worker, ECHO, NOW + 200)
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["first", "second", "late"]
    assert runtime.account["last_called"]["timestamp"] == NOW + 100


@pytest.mark.parametrize(
    ("kind", "summary"),
    [
        ("DEVICE_ARBITRATION", "nearby device"),
        ("ASR_TIMEOUT", "timeout"),
        ("GENERAL", ""),
    ],
)
async def test_filtered_nonwake_record_retires_hint(runtime, kind, summary):
    """A matched non-command settles acquisition before the consumer filters it."""
    runtime.history.side_effect = [
        [record(ECHO, NOW, summary, kind)],
        [record(ECHO, NOW + 1, "late command")],
    ]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    runtime.history.assert_awaited_once()
    runtime.worker.publish.assert_awaited_once()
    assert runtime.worker.watermarks == {ECHO: NOW}
    assert not voice(runtime)
    assert runtime.account.get("last_called") is None


async def test_wake_only_retries_without_advancing_watermark(runtime):
    runtime.history.return_value = [record(ECHO, NOW, "wake", "WAKE_WORD_ONLY")]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 6
    assert runtime.worker.publish.await_count == 6
    assert not runtime.worker.watermarks or ECHO not in runtime.worker.watermarks
    assert not voice(runtime)


async def test_false_hint_is_exhausted_and_next_burst_has_its_own_window(runtime):
    """Malformed and stale records cannot satisfy a hint."""
    worker = runtime.worker
    runtime.history.return_value = [
        None,
        record(ECHO, NOW - 60_001, "stale"),
        record(ECHO, "bad timestamp", "bad"),
        {"deviceSerialNumber": ECHO, "description": ["invalid"]},
    ]
    queue(worker, ECHO, NOW)
    await worker.task
    assert not worker.pending
    assert runtime.history.await_count == 3
    assert not voice(runtime)

    later = NOW + 600_000
    runtime.history.return_value = [record(SONOS, later, "new")]
    queue(worker, SONOS, later)
    await worker.task
    assert runtime.history.await_args.kwargs["start_time"] == later - 60_000
    assert [item["summary"] for item in voice(runtime)] == ["new"]


async def test_distinct_hint_restarts_debounce_but_duplicate_does_not(
    runtime, monkeypatch
):
    worker = runtime.worker
    clock = activity.time
    clock.monotonic.return_value = 100
    worker.timing.interval = 4
    delays = []

    async def sleep(delay):
        delays.append(delay)
        clock.monotonic.return_value += delay
        if len(delays) == 1:
            clock.monotonic.return_value = 103
            queue(worker, ECHO, NOW + 3_000)
            assert worker.deadline == 104
            queue(worker, SONOS, NOW + 3_000)
            assert worker.deadline == 107
            clock.monotonic.return_value = 104

    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    runtime.history.return_value = [
        record(SONOS, NOW + 3_000, "second"),
        record(ECHO, NOW, "first"),
    ]
    queue(worker, ECHO, NOW)
    await worker.task
    assert delays == [4, 3]
    runtime.history.assert_awaited_once()
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


async def test_hint_during_read_matches_current_page(runtime):
    """A new hint sees the in-flight page and leaves no extra timer."""
    worker = runtime.worker
    entered = asyncio.Event()
    release = asyncio.Event()

    async def read(*args, **kwargs):
        entered.set()
        await release.wait()
        return [record(SONOS, NOW + 1_000, "second"), record(ECHO, NOW, "first")]

    runtime.history.side_effect = read
    queue(worker, ECHO, NOW)
    task = worker.task
    try:
        await asyncio.wait_for(entered.wait(), 2)
        queue(worker, SONOS, NOW + 1_000)
        assert worker.task is task
    finally:
        release.set()
        await task
    runtime.history.assert_awaited_once()
    assert worker.deadline is None
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


async def test_request_during_a_long_probe_is_published_by_the_next_read(runtime):
    """Replay t-d-d's Sonos, overhearing Echo, and third-device sequence."""
    overhearing = "OVERHEARING"
    sonos = record(SONOS, NOW + 2_000, "sonos request")
    echo = record(ECHO, NOW + 6_000, "echo request")
    del sonos["recordKey"]
    echo["recordKey"] = "opaque"
    reads = 0
    published_at = {}

    async def history(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            queue(runtime.worker, ECHO, NOW + 5_000)
            return [sonos]
        return [echo, sonos]

    runtime.history.side_effect = history
    publish = runtime.worker.publish

    async def recording_publish(matched):
        for item in matched:
            published_at[item["description"]["summary"]] = reads
        return await publish(matched)

    runtime.worker.publish = recording_publish
    queue(runtime.worker, SONOS, NOW)
    queue(runtime.worker, overhearing, NOW + 300)
    await runtime.worker.task
    assert published_at == {"sonos request": 1, "echo request": 2}
    assert [item["serial"] for item in voice(runtime)] == [SONOS, ECHO]


async def test_read_completion_owns_one_retry_deadline(runtime, monkeypatch):
    worker = runtime.worker
    clock = activity.time
    clock.monotonic.return_value = 100
    worker.timing.interval = 4
    delays = []

    async def sleep(delay):
        delays.append(delay)
        clock.monotonic.return_value += delay

    async def read(*args, **kwargs):
        if runtime.history.await_count == 1:
            clock.monotonic.return_value = 105
            queue(worker, SONOS, NOW + 1_000)
            assert worker.deadline == 109
            clock.monotonic.return_value = 106
            return [record(ECHO, NOW, "first")]
        return [record(SONOS, NOW + 1_000, "second")]

    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    runtime.history.side_effect = read
    queue(worker, ECHO, NOW)
    await worker.task
    assert delays == [4, 4]
    assert runtime.history.await_count == 2
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


async def test_hint_during_publication_is_read_next(runtime):
    worker = runtime.worker
    entered = asyncio.Event()
    release = asyncio.Event()
    publish = worker.publish.side_effect
    runtime.history.side_effect = [
        [record(ECHO, NOW, "first")],
        [record(SONOS, NOW + 1_000, "second")],
    ]

    async def publish_then_pause(records):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await publish(records)

    worker.publish.side_effect = publish_then_pause
    queue(worker, ECHO, NOW)
    task = worker.task
    try:
        await asyncio.wait_for(entered.wait(), 2)
        queue(worker, SONOS, NOW + 1_000)
        assert worker.task is task
    finally:
        release.set()
        await task
    assert runtime.history.await_count == 2
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


async def test_match_resets_the_shared_miss_counter(runtime):
    """The remaining hint gets the normal retry budget after another matches."""
    runtime.history.side_effect = [
        [],
        [],
        [record(ECHO, NOW, "first")],
        [],
        [],
        [record(SONOS, NOW, "second")],
    ]
    queue(runtime.worker, ECHO, NOW)
    queue(runtime.worker, SONOS, NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 6
    assert [item["serial"] for item in voice(runtime)] == [ECHO, SONOS]


@pytest.mark.asyncio
async def test_direct_history_leaves_pending_hint_untouched(runtime):
    """Direct history selects the newest eligible parent without consuming hints."""
    worker = runtime.worker
    runtime.direct.return_value = {
        "serialNumber": SONOS,
        "timestamp": NOW + 20,
        "summary": "latest",
    }
    queue(worker, SONOS, NOW)
    await refresh_last_called(runtime.hass, runtime.login, EMAIL)

    runtime.direct.assert_awaited_once_with(runtime.login, retry_on_429=False)
    runtime.history.assert_not_awaited()
    assert worker.pending == [activity.ActivityHint(SONOS, CUSTOMER, NOW)]
    assert not worker.watermarks
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert runtime.account["last_called"]["timestamp"] == NOW + 20
    assert not voice(runtime)

    runtime.history.return_value = [
        record(SONOS, NOW + 20, "latest"),
        record(SONOS, NOW + 10, "still eligible"),
    ]
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["still eligible", "latest"]


async def test_manual_and_push_selections_preserve_newest_parent(runtime):
    initial = {
        "serialNumber": ECHO,
        "timestamp": NOW,
        "summary": "first",
        "response": "original response",
    }
    runtime.direct.side_effect = [
        initial,
        {**initial, "response": "revised response"},
        {"serialNumber": "THIRD", "timestamp": NOW - 1, "summary": "older"},
    ]
    runtime.history.side_effect = [
        [record(SONOS, NOW + 1, "second")],
        [record(ECHO, NOW, "late")],
    ]
    worker = runtime.worker

    await refresh_last_called(runtime.hass, runtime.login, EMAIL)
    await refresh_last_called(runtime.hass, runtime.login, EMAIL)
    assert runtime.account["last_called"]["response"] == "original response"
    assert not worker.watermarks
    assert not voice(runtime)

    queue(worker, SONOS, NOW + 1)
    await worker.task
    queue(worker, ECHO, NOW + 2)
    await worker.task
    await refresh_last_called(runtime.hass, runtime.login, EMAIL)

    assert runtime.account["last_called"]["serialNumber"] == SONOS
    assert runtime.account["last_called"]["timestamp"] == NOW + 1
    assert [event["summary"] for event in voice(runtime)] == ["second", "late"]
    assert not worker.pending


@pytest.mark.asyncio
async def test_late_near_timestamp_on_same_device_does_not_roll_back_last_called(
    runtime,
):
    """A late distinct parent emits individual events without moving state backwards."""
    worker = runtime.worker
    newer = record(ECHO, NOW, "what time is it", response="The time is 5:00 a.m.")
    older = record(ECHO, NOW - 116, "what time is it", response="It's 05:00 AM")
    runtime.history.side_effect = [[newer], [older, newer]]

    queue(worker, ECHO, NOW)
    await worker.task
    queue(worker, ECHO, NOW + 1_000)
    await worker.task

    assert [(event["timestamp"], event["response"]) for event in voice(runtime)] == [
        (NOW, "The time is 5:00 a.m."),
        (NOW - 116, "It's 05:00 AM"),
    ]
    assert runtime.account["last_called"]["timestamp"] == NOW
    assert runtime.account["last_called"]["response"] == "The time is 5:00 a.m."


async def test_response_revision_does_not_reopen_matched_parent(runtime):
    original = record(ECHO, NOW, "time", response="The time is 2:14 AM")
    revised = {
        **original,
        "alexaResponse": "The current time is 2:14 AM",
    }
    runtime.history.side_effect = [[original], [revised], [revised], [revised]]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    queue(runtime.worker, ECHO, NOW + 1000)
    await runtime.worker.task

    assert runtime.worker.watermarks == {ECHO: NOW}
    assert [event["response"] for event in voice(runtime)] == [
        original["alexaResponse"]
    ]
    assert runtime.account["last_called"]["response"] == original["alexaResponse"]


async def test_alexapy_preserves_child_items_with_independent_timestamps(monkeypatch):
    """Verify the installed normalizer retains raw child fields in conversionDetails."""
    monkeypatch.setattr(
        activity.AlexaAPI, "find_wake_word", AsyncMock(return_value="Alexa")
    )
    transcript = {
        "recordItemType": "CUSTOMER_TRANSCRIPT",
        "timestamp": NOW + 5,
        "transcriptText": "Alexa, what time is it?",
    }
    response = {
        "recordItemType": "ALEXA_RESPONSE",
        "timestamp": NOW + 15,
        "transcriptText": "The current time is 2:14 AM",
    }
    key = f"customer#{NOW}#type#{ECHO}"
    normalized = await activity.AlexaAPI._normalize_history_record(
        None,
        {
            "recordKey": key,
            "customerId": CUSTOMER,
            "timestamp": NOW,
            "voiceHistoryRecordItems": [transcript, response],
        },
    )
    assert normalized["recordKey"] == key
    assert normalized["creationTimestamp"] == NOW
    assert normalized["conversionDetails"] == {
        "CUSTOMER_TRANSCRIPT": [transcript],
        "ALEXA_RESPONSE": [response],
    }
    assert normalized["alexaResponse"] == response["transcriptText"]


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

    async def read_direct(*args, **kwargs):
        started.set()
        await release.wait()
        raise AlexapyTooManyRequestsError

    release_backoff = asyncio.Event()
    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    runtime.direct.side_effect = read_direct
    forced = asyncio.create_task(
        refresh_last_called(runtime.hass, runtime.login, EMAIL)
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        queue(runtime.worker, SONOS, NOW)
        await real_sleep(0)
        await real_sleep(0)
        await real_sleep(0)
        release.set()
        await forced
        await asyncio.wait_for(cooldown.wait(), 2)
        runtime.history.assert_not_awaited()
        assert runtime.account["last_called_api_lock"].locked() is False
        clock.monotonic.return_value = runtime.account["activity_backoff_until"]
        runtime.history.return_value = [record(SONOS, NOW, "after cooldown")]
    except BaseException:
        forced.cancel()
        if runtime.worker.task is not None:
            runtime.worker.task.cancel()
        raise
    finally:
        release.set()
        release_backoff.set()
        tasks = [forced]
        if runtime.worker.task is not None:
            tasks.append(runtime.worker.task)
        await asyncio.gather(*tasks, return_exceptions=True)
    await runtime.worker.task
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
    queue(runtime.worker, SONOS, NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 2
    assert runtime.account["last_called"]["serialNumber"] == SONOS


@pytest.mark.asyncio
async def test_alexapy_one_page_defaults_and_normalizes_alexa_plus(
    runtime, monkeypatch
):
    """Exercise AlexaPy 1.40.1's pagination boundary and transcript normalization."""
    page = AsyncMock(
        return_value={
            "encodedRequestToken": "more",
            "customerHistoryRecords": [
                {
                    "recordKey": f"record#customer#type#{SONOS}",
                    "customerId": CUSTOMER,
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
    queue(runtime.worker, SONOS, NOW)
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
        return [record(ECHO, later, "after stall")]

    monkeypatch.setattr(activity, "_HISTORY_REQUEST_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(activity, "LAST_CALLED_CONN_BACKOFF_S", 0)
    runtime.history.side_effect = read
    queue(worker, ECHO, NOW)
    task = worker.task
    try:
        await asyncio.wait_for(entered.wait(), 1)
        queue(worker, ECHO, later)
        await asyncio.wait_for(asyncio.shield(task), 1)
    finally:
        blocked.set()
        await task
    assert [item["summary"] for item in voice(runtime)] == ["after stall"]


@pytest.mark.asyncio
async def test_cancelled_activity_task_allows_new_cycle(runtime):
    """A cancelled worker must not prevent future qualified hints from probing."""
    worker = runtime.worker
    queue(worker, ECHO, NOW)
    old_task = worker.task
    old_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old_task

    later = NOW + 90_000
    runtime.history.return_value = [record(SONOS, later, "after cancellation")]
    queue(worker, SONOS, later)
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
    queue(worker, ECHO, NOW)
    await worker.task
    report.assert_called_once_with(runtime.hass, runtime.login, EMAIL)
    assert not worker.pending

    later = NOW + 90_000
    runtime.history.side_effect = None
    runtime.history.return_value = [record(ECHO, later, "after relogin")]
    queue(worker, ECHO, later)
    await worker.task
    assert [item["summary"] for item in voice(runtime)] == ["after relogin"]


@pytest.mark.parametrize("customer", [None, "", "other"])
async def test_missing_or_other_profile_cannot_resolve(runtime, customer):
    worker = runtime.worker
    raw = record(ECHO, NOW, "unmatched")
    if customer is None:
        del raw["customerId"]
    else:
        raw["customerId"] = customer
    runtime.history.side_effect = [[raw], [raw], [raw, record(ECHO, NOW + 1, "match")]]
    queue(worker, ECHO, NOW, None)
    assert worker.task is None
    queue(worker, ECHO, NOW)
    await worker.task
    assert runtime.history.await_count == 3
    assert [event["summary"] for event in voice(runtime)] == ["match"]


async def test_matches_all_keys_and_retires_on_one_page(runtime):
    worker = runtime.worker
    queue(worker, ECHO, NOW)
    queue(worker, ECHO, NOW + 20)
    queue(worker, SONOS, NOW + 30)
    assert len(worker.pending) == 2
    runtime.history.return_value = [
        record(SONOS, NOW + 20, "second"),
        record(ECHO, NOW - 10_001, "too old"),
        record(ECHO, NOW - 10_000, "boundary"),
    ]
    await worker.task
    runtime.history.assert_awaited_once()
    assert [event["summary"] for event in voice(runtime)] == ["boundary", "second"]


async def test_kitchen_replay_ignores_later_record_on_unrelated_studio_hint(runtime):
    worker = runtime.worker
    kitchen_at = 1796313057886
    first = record(
        ECHO, kitchen_at, "what is the date", response="Today is December 3, 2026."
    )
    second = record(
        ECHO,
        kitchen_at + 1388,
        "what is the date",
        response="Today is Thursday, December 3",
    )
    runtime.history.return_value = [first]
    queue(worker, ECHO, kitchen_at + 49)
    await worker.task

    runtime.history.return_value = [second, first]
    queue(worker, SONOS, 1796313104366)
    await worker.task
    assert runtime.history.await_count == 4
    assert [event["timestamp"] for event in voice(runtime)] == [kitchen_at]
    assert runtime.account["last_called"]["timestamp"] == kitchen_at


async def test_initial_watermark_is_strict_at_30_seconds(runtime):
    worker = runtime.worker
    queue(worker, ECHO, NOW - 25_000)
    activity.time.time.return_value = NOW / 1000
    runtime.history.return_value = [
        record(ECHO, NOW - 30_000, "at watermark"),
        record(ECHO, NOW - 29_999, "after watermark"),
    ]
    await worker.task
    assert [event["summary"] for event in voice(runtime)] == ["after watermark"]


async def test_replaced_worker_keeps_account_watermarks(runtime):
    first = record(ECHO, NOW, "first")
    runtime.history.return_value = [first]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task

    runtime.worker.stop()
    replacement = ActivityWorker(
        runtime.hass, runtime.account, runtime.login, runtime.worker.publish
    )
    runtime.history.side_effect = [[first], [first, record(ECHO, NOW + 2, "next")]]
    queue(replacement, ECHO, NOW + 1)
    await replacement.task
    assert [event["summary"] for event in voice(runtime)] == ["first", "next"]


async def test_same_login_reuses_worker_and_preserves_hint(runtime):
    """Repeated setup preserves queued work and uses the latest publisher."""
    runtime.account["activity_worker"] = worker = runtime.worker
    queue(worker, ECHO, NOW)
    runtime.history.return_value = [record(ECHO, NOW, "lights on")]
    publish = AsyncMock(wraps=worker.publish)
    assert (
        ActivityWorker.for_account(
            runtime.hass, runtime.account, runtime.login, publish
        )
        is worker
    )
    await asyncio.wait_for(worker.task, 2)
    publish.assert_awaited_once()
    assert [item["serial"] for item in voice(runtime)] == [ECHO]


async def test_dnd_refresh_for_matched_command_when_another_device_wins(runtime):
    """A single DND refresh covers older commands in the same matched page."""
    queue(runtime.worker, ECHO, NOW)
    queue(runtime.worker, SONOS, NOW)
    runtime.history.return_value = [
        record(ECHO, NOW, "turn on do not disturb"),
        record(ECHO, NOW + 1, "turn off do not disturb"),
        record(SONOS, NOW + 2, "lights on"),
    ]
    await asyncio.wait_for(runtime.worker.task, 2)
    assert runtime.account["last_called"]["serialNumber"] == SONOS
    runtime.update_dnd.assert_awaited_once_with(runtime.login)


async def test_customer_hints_retire_individually_and_logs_mask_both_ids(
    runtime, caplog
):
    """A match leaves a second profile on the same device eligible for retry."""
    from alexapy.helpers import hide_serial, obfuscate

    second_customer = "CUSTOMER-SECOND-PRIVATE"
    first_record = record(SONOS, NOW, "first profile")
    second_record = {
        **record(SONOS, NOW + 1, "second profile"),
        "customerId": second_customer,
    }
    push = {"destinationUserId": second_customer}
    runtime.history.side_effect = [[first_record], [first_record, second_record]]
    with caplog.at_level("DEBUG"):
        queue(runtime.worker, SONOS, NOW)
        queue(runtime.worker, SONOS, NOW, second_customer)
        await runtime.worker.task

    assert runtime.history.await_count == 2
    assert [event["summary"] for event in voice(runtime)] == [
        "first profile",
        "second profile",
    ]
    assert CUSTOMER not in caplog.text
    assert second_customer not in caplog.text
    for sanitize in (hide_serial, obfuscate):
        assert sanitize(push)["destinationUserId"] != second_customer
        assert sanitize(second_record)["customerId"] != second_customer
    assert push["destinationUserId"] == second_customer
    assert second_record["customerId"] == second_customer


def test_alexapy_http2_logger_does_not_log_raw_push_chunks(caplog, monkeypatch):
    """Transport chunks cannot be safely masked until a directive is parsed."""
    logger = logging.getLogger("alexapy.alexahttp2")
    monkeypatch.setattr(logger, "filters", list(logger.filters))
    activity.protect_push_logs()
    with caplog.at_level("DEBUG", logger=logger.name):
        logger.debug("Received raw message: %s", '{"destinationUserId":"FIRST')
        logger.debug("Received raw message: %s", 'SECOND"}')
        logger.debug("HTTP2 login error: %s", '{"customerId":"THIRD"}')
        logger.debug("HTTP2 directives stream accepted (status=%s)", 200)
    assert [record.getMessage() for record in caplog.records] == [
        "HTTP2 directives stream accepted (status=200)"
    ]


@pytest.mark.parametrize(
    ("kind", "summary", "meaningful", "human"),
    [
        ("GENERAL", "lights", True, True),
        ("CIF", "sí", True, True),
        ("NO_TEXT_OR_AUDIO_STORED", "明日の天気", True, True),
        ("ROUTINES_3P", None, True, False),
        ("ROUTINES_3P", "routine", True, False),
        ("DEVICE_ARBITRATION", "lights", False, False),
        ("ASR_TIMEOUT", "lights", False, False),
        ("WAKE_WORD_ONLY", "lights", False, False),
        ("GENERAL", "  ! ", False, False),
        ("NO_TEXT_OR_AUDIO_STORED", "", False, False),
        ("OTHER", "lights", False, False),
    ],
)
async def test_activity_classification(runtime, kind, summary, meaningful, human):
    item = record(ECHO, NOW, summary, kind)
    assert bool(await runtime.worker.publish([item])) is meaningful
    assert bool(voice(runtime)) is human
    assert bool(runtime.account.get("last_called")) is human
    assert bool(runtime.account.get("last_active")) is meaningful
    events = [
        c.args[1]
        for c in runtime.hass.bus.async_fire.call_args_list
        if c.args[0] == "alexa_media_activity"
    ]
    assert len(events) == int(meaningful)
    if meaningful:
        assert events[0]["utterance_type"] == kind


async def test_mixed_activity_batch_one_read_and_independent_selections(runtime):
    first = record(ECHO, NOW, "good night")
    routine = record(SONOS, NOW + 1, None, "ROUTINES_3P")
    reply = record(ECHO, NOW + 2, "yes", "CIF")
    final = record(SONOS, NOW + 3, "routine", "ROUTINES_3P")
    runtime.history.return_value = [reply, final, routine, first, first]
    queue(runtime.worker, ECHO, NOW)
    queue(runtime.worker, SONOS, NOW + 1)
    await runtime.worker.task
    runtime.history.assert_awaited_once()
    events = [
        c.args[1]
        for c in runtime.hass.bus.async_fire.call_args_list
        if c.args[0] == "alexa_media_activity"
    ]
    assert [event["timestamp"] for event in events] == list(range(NOW, NOW + 4))
    assert [event["timestamp"] for event in voice(runtime)] == [NOW, NOW + 2]
    assert runtime.account["last_called"]["serialNumber"] == ECHO
    assert runtime.account["last_active"]["serialNumber"] == SONOS
    assert runtime.account["last_called"]["timestamp"] == NOW + 2
    assert runtime.account["last_active"]["timestamp"] == NOW + 3
    assert not await runtime.worker.publish([final, first])
    active_events = [
        c
        for c in runtime.hass.bus.async_fire.call_args_list
        if c.args[0] == "alexa_media_last_active_event"
    ]
    assert len(active_events) == 1


async def test_extended_rvh_metadata_preserved_without_publication(
    runtime, monkeypatch, caplog
):
    """Retain normalized metadata through matching without exposing identities."""
    monkeypatch.setattr(
        activity.AlexaAPI, "find_wake_word", AsyncMock(return_value="alexa")
    )
    raw = {
        "recordKey": f"test#{NOW}#type#{ECHO}",
        "timestamp": NOW,
        "customerId": CUSTOMER,
        "utteranceType": "GENERAL",
        "device": {"deviceName": "Private device name"},
        "personsInfo": [{"personId": "private-person-id"}],
        "voiceHistoryRecordItems": [
            {"recordItemType": "CUSTOMER_TRANSCRIPT", "transcriptText": "alexa lights"}
        ],
    }
    item = await activity.AlexaAPI._normalize_history_record(runtime.login, raw)
    assert item["deviceName"] == raw["device"]["deviceName"]
    assert item["personsInfo"] == raw["personsInfo"]
    runtime.history.return_value = [item]
    with caplog.at_level(logging.DEBUG, logger="custom_components.alexa_media"):
        queue(runtime.worker, ECHO, NOW)
        await runtime.worker.task
    runtime.worker.publish.assert_awaited_once_with([item])
    assert runtime.account["last_called"]["summary"] == "lights"
    assert runtime.account["last_active"]["summary"] == "lights"
    for call in runtime.hass.bus.async_fire.call_args_list:
        assert "deviceName" not in call.args[1]
        assert "personsInfo" not in call.args[1]
    for selection in ("last_called", "last_active"):
        assert "deviceName" not in runtime.account[selection]
        assert "personsInfo" not in runtime.account[selection]
    assert "Private device name" not in caplog.text
    assert "private-person-id" not in caplog.text


async def test_delayed_same_device_activity_does_not_regress_state(runtime):
    newer = record(ECHO, NOW, "new")
    older = record(ECHO, NOW - 1, "late")
    next_record = record(ECHO, NOW + 2, "next")
    runtime.history.side_effect = [[newer], [newer, older], [newer, older, next_record]]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    queue(runtime.worker, ECHO, NOW + 1)
    await runtime.worker.task
    assert runtime.history.await_count == 3
    assert [item["summary"] for item in voice(runtime)] == ["new", "late", "next"]
    assert runtime.account["last_called"]["timestamp"] == NOW + 2
    assert runtime.account["last_active"]["timestamp"] == NOW + 2
    active_events = [
        c.args[1]
        for c in runtime.hass.bus.async_fire.call_args_list
        if c.args[0] == "alexa_media_last_active_event"
    ]
    assert [event["timestamp"] for event in active_events] == [NOW, NOW + 2]


async def test_routine_dnd_text_does_not_trigger_voice_side_effect(runtime):
    await runtime.worker.publish([record(ECHO, NOW, "do not disturb", "ROUTINES_3P")])
    runtime.update_dnd.assert_not_awaited()


async def test_distinct_parent_keys_at_same_timestamp(runtime):
    first = record(ECHO, NOW, "one")
    second = {
        **first,
        "recordKey": "different-parent",
        "description": {"summary": "two"},
    }
    await runtime.worker.publish([first, second, first])
    assert [item["summary"] for item in voice(runtime)] == ["one", "two"]
    assert not await runtime.worker.publish([second, first])
    assert runtime.account["last_active"]["timestamp"] == NOW


@pytest.mark.asyncio
async def test_worker_stays_on_its_marketplace_across_sibling_changes(runtime):
    """An added/removed same-email sibling cannot steal the worker or its records."""
    runtime.login.url = "amazon.com"
    worker = runtime.worker
    first = NOW
    second = NOW + 20_000
    third = NOW + 40_000

    async def deliver(timestamp, summary):
        runtime.history.return_value = [record(ECHO, timestamp, summary)]
        queue(worker, ECHO, timestamp)
        await worker.task

    await deliver(first, "first")
    sibling = install_account(
        runtime.hass,
        EMAIL,
        {"login_obj": SimpleNamespace(email=EMAIL, url="amazon.co.uk")},
        url="amazon.co.uk",
    )
    await deliver(second, "second")
    assert sibling.get("last_called") is None
    remove_account(runtime.hass, EMAIL, "amazon.co.uk")
    await deliver(third, "third")
    assert [item["timestamp"] for item in voice(runtime)] == [first, second, third]
    assert runtime.account["last_called"]["timestamp"] == third
    assert runtime.history.await_count == 3
    assert all(
        call.args[0] is runtime.login for call in runtime.history.await_args_list
    )

    # Retire the owning entry during the next read; the result cannot publish.
    async def remove_owner(*args, **kwargs):
        remove_account(runtime.hass, EMAIL, "amazon.com")
        return [record(ECHO, NOW + 60_000, "retired")]

    runtime.history.side_effect = remove_owner
    queue(worker, ECHO, NOW + 60_000)
    await worker.task
    assert runtime.account["last_called"]["timestamp"] == third
    assert len(voice(runtime)) == 3
    assert not worker.pending


@pytest.mark.asyncio
async def test_invalid_serial_does_not_start_worker(runtime):
    runtime.worker.hint("", CUSTOMER, "invalid")
    assert runtime.worker.task is None
    assert not runtime.worker.pending
    runtime.history.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_pages_retire_after_bounded_retries(runtime):
    runtime.history.side_effect = [None, {"unexpected": True}, "bad"]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 3
    assert not runtime.worker.pending
    assert not voice(runtime)
    runtime.direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_type_error_retires_cycle_and_later_hint_recovers(
    runtime, monkeypatch
):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    monkeypatch.setattr(activity, "time", clock)

    async def sleep(delay):
        clock.monotonic.return_value += delay

    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    runtime.history.side_effect = TypeError("bad header")
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    runtime.history.assert_awaited_once()
    assert not runtime.worker.pending
    assert not voice(runtime)
    assert runtime.account["activity_backoff_until"] == 160
    assert runtime.account["activity_backoff_reason"] == "serialization"
    runtime.history.side_effect = None
    runtime.history.return_value = [record(ECHO, NOW + 20_000, "recovered")]
    queue(runtime.worker, ECHO, NOW + 20_000)
    await runtime.worker.task
    assert [item["summary"] for item in voice(runtime)] == ["recovered"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_wake_only_cannot_override_successful_match(runtime, reverse):
    worker = runtime.worker
    worker.misses = 5
    queue(worker, ECHO, NOW)
    queue(worker, SONOS, NOW)
    hints = tuple(worker.pending)
    if reverse:
        worker.pending.reverse()
    worker.misses = 5
    worker.match(
        [record(ECHO, NOW, "spoken"), record(SONOS, NOW, "", "WAKE_WORD_ONLY")],
        hints,
    )
    assert worker.misses == 0
    assert [hint.serial for hint in worker.pending] == [SONOS]
    worker.stop()
    await asyncio.gather(worker.task, return_exceptions=True)


async def test_hint_during_final_miss_gets_own_read(runtime):
    worker = runtime.worker

    async def history(*args, **kwargs):
        if runtime.history.await_count == 3:
            queue(worker, SONOS, NOW + 1000)
        if runtime.history.await_count == 4:
            return [record(SONOS, NOW + 1000, "new command")]
        return []

    runtime.history.side_effect = history
    queue(worker, ECHO, NOW)
    await worker.task
    assert runtime.history.await_count == 4
    assert [event["summary"] for event in voice(runtime)] == ["new command"]


async def test_hint_during_timing_save_gets_read(runtime, adaptive_clock):
    worker = runtime.worker
    worker.timing.first_probe_successes = 4

    async def save(_data):
        queue(worker, SONOS, NOW + 1000)
        runtime.history.return_value = [record(SONOS, NOW + 1000, "second")]

    runtime.account["activity_timing_store"] = SimpleNamespace(
        async_save=AsyncMock(side_effect=save)
    )
    runtime.history.return_value = [record(ECHO, NOW, "first")]
    queue(worker, ECHO, NOW)
    await worker.task
    assert runtime.history.await_count == 2
    assert [event["summary"] for event in voice(runtime)] == ["first", "second"]


@pytest.mark.parametrize(
    "result, retained", [(None, True), ({"malformed": True}, True), ([], False)]
)
async def test_worker_preserves_backoff_until_confirmed_page(runtime, result, retained):
    runtime.account["activity_429_backoff"] = 50.0
    runtime.history.return_value = result
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    assert ("activity_429_backoff" in runtime.account) is retained


async def test_direct_ambiguous_no_result_preserves_backoff(runtime):
    runtime.account["activity_429_backoff"] = 50.0
    runtime.direct.return_value = None
    await refresh_last_called(runtime.hass, runtime.login, EMAIL)
    assert runtime.account["activity_429_backoff"] == 50.0
    runtime.direct.return_value = {
        "serialNumber": ECHO,
        "timestamp": NOW,
        "summary": "confirmed",
    }
    await refresh_last_called(runtime.hass, runtime.login, EMAIL)
    assert "activity_429_backoff" not in runtime.account


async def test_cold_device_recovers_after_429_with_advancing_clocks(
    runtime, monkeypatch
):
    """A retained hint does not age out while waiting for its first valid page."""
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    clock.time.return_value = NOW / 1000

    async def sleep(delay):
        clock.monotonic.return_value += delay
        clock.time.return_value += delay

    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    monkeypatch.setattr(activity.random, "uniform", lambda low, high: low)
    runtime.history.side_effect = [
        AlexapyTooManyRequestsError,
        [record(ECHO, NOW, "recovered")],
    ]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    assert clock.time.return_value >= NOW / 1000 + 30
    assert runtime.history.await_count == 2
    assert [event["summary"] for event in voice(runtime)] == ["recovered"]
    assert runtime.account["last_called"]["timestamp"] == NOW


async def test_pending_hint_keeps_deduplication_across_cooldowns(runtime, monkeypatch):
    """Newer activity cannot evict a key still reachable by a pending hint."""
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    clock.time.return_value = NOW / 1000

    async def sleep(delay):
        clock.monotonic.return_value += delay
        clock.time.return_value += delay

    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    monkeypatch.setattr(activity.random, "uniform", lambda low, high: high)
    worker = runtime.worker
    runtime.account["activity_worker"] = worker
    worker.watermarks[ECHO] = NOW - 1000
    old = record(ECHO, NOW - 5000, "out of order")
    old_key = activity.activity_key(old, activity.eligible_activity(old))
    unrelated_key = ("UNRELATED", NOW - 5000, "unrelated")
    runtime.account["published_activity"] = {unrelated_key}
    retained = []

    async def history(*args, **kwargs):
        call = runtime.history.await_count
        if call in (2, 4):
            raise AlexapyTooManyRequestsError
        if call in (3, 5):
            serial = SONOS if call == 3 else "STUDIO"
            timestamp = int(clock.time.return_value * 1000)
            worker.hint(serial, CUSTOMER, "test")
            return [old, record(serial, timestamp, serial)]
        if call == 6:
            retained.append(set(runtime.account["published_activity"]))
        if call == 7:
            return [old, record(ECHO, NOW, "resolved")]
        return [old]

    runtime.history.side_effect = history
    queue(worker, ECHO, NOW)
    await worker.task

    assert clock.time.return_value > NOW / 1000 + 120
    assert runtime.history.await_count == 7
    assert [event["summary"] for event in voice(runtime)] == [
        "out of order",
        SONOS,
        "STUDIO",
        "resolved",
    ]
    assert len(retained) == 1
    assert old_key in retained[0]
    assert unrelated_key not in retained[0]
    assert old_key not in runtime.account["published_activity"]
    assert worker.watermarks[ECHO] == NOW


async def test_failed_page_does_not_restart_exponential_backoff(runtime, monkeypatch):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    monkeypatch.setattr(activity, "time", clock)

    async def sleep(delay):
        clock.monotonic.return_value += delay

    monkeypatch.setattr(
        activity, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock)
    )
    monkeypatch.setattr(activity.random, "uniform", lambda low, high: low)
    runtime.history.side_effect = [
        AlexapyTooManyRequestsError,
        None,
        AlexapyTooManyRequestsError,
    ]
    queue(runtime.worker, ECHO, NOW)
    await runtime.worker.task
    assert runtime.history.await_count == 3
    assert runtime.account["activity_429_backoff"] == 60.0


@pytest.mark.parametrize(
    "scenario, calls, delays",
    [
        ("recover", 2, [30.0]),
        ("existing_cooldown", 1, [30.0]),
        ("exhausted", 3, [30.0, 60.0]),
        ("connection", 1, []),
    ],
)
async def test_startup_throttle_recovery(runtime, monkeypatch, scenario, calls, delays):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    for module in (activity, last_called, alexa_media):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(activity.random, "uniform", lambda low, high: low)
    waits = []

    async def sleep(delay):
        waits.append(delay)
        clock.monotonic.return_value += delay

    monkeypatch.setattr(
        alexa_media,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    confirmed = {"serialNumber": ECHO, "timestamp": NOW, "summary": "confirmed"}
    if scenario == "recover":
        runtime.direct.side_effect = [AlexapyTooManyRequestsError, confirmed]
    elif scenario == "existing_cooldown":
        runtime.account.update(
            {
                "activity_backoff_reason": "throttled",
                "activity_backoff_until": 130,
                "activity_429_backoff": 30,
            }
        )
        runtime.direct.return_value = confirmed
    elif scenario == "exhausted":
        runtime.direct.side_effect = AlexapyTooManyRequestsError
    else:
        runtime.direct.side_effect = AlexapyConnectionError

    await alexa_media._async_update_last_called_background(
        runtime.hass, runtime.login, EMAIL
    )
    assert runtime.direct.await_count == calls
    assert waits == delays
    if scenario in ("recover", "existing_cooldown"):
        assert runtime.account["last_called"]["summary"] == "confirmed"
        assert "activity_429_backoff" not in runtime.account


async def test_startup_retry_cancelled_during_cooldown(runtime, monkeypatch):
    runtime.direct.side_effect = AlexapyTooManyRequestsError
    sleeping = asyncio.Event()
    gate = asyncio.Event()

    async def sleep(_delay):
        sleeping.set()
        await gate.wait()

    monkeypatch.setattr(
        alexa_media,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    task = asyncio.create_task(
        alexa_media._async_update_last_called_background(
            runtime.hass, runtime.login, EMAIL
        )
    )
    try:
        await asyncio.wait_for(sleeping.wait(), timeout=2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    runtime.direct.assert_awaited_once()
    assert not runtime.account["last_called_api_lock"].locked()


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("stalled", [False, True])
async def test_real_history_transport_cooldown(runtime, monkeypatch, direct, stalled):
    """Exercise AlexaPy's actual retry boundary under the AMP history lock."""
    monkeypatch.setattr(
        activity.AlexaAPI, "get_customer_history_records", ORIGINAL_HISTORY
    )
    monkeypatch.setattr(activity.AlexaAPI, "get_last_device_serial", ORIGINAL_DIRECT)
    login = runtime.login
    login.url = "amazon.com"
    login.csrf_token = "csrf"  # nosec B105 - synthetic test value
    login.csrf_token_created_at = int(time.time())
    login._refresh_session_if_expired = AsyncMock()
    login._ssl = None
    login.stats = {"api_calls": 0}
    limited = SimpleNamespace(
        status=429,
        reason="Too Many Requests",
        content_type="application/json",
        request_info=SimpleNamespace(method="POST", url="https://www.amazon.ca/rvh"),
        text=AsyncMock(return_value="Too many requests"),
        release=Mock(),
    )
    cancelled = asyncio.Event()

    async def stall(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    login.session.post = AsyncMock(
        side_effect=stall if stalled else None, return_value=limited
    )
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    clock.time.return_value = NOW / 1000
    monkeypatch.setattr(activity, "time", clock)
    monkeypatch.setattr(activity.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(activity, "_HISTORY_REQUEST_TIMEOUT", 0.05)
    runtime.account["activity_429_backoff"] = 30

    if direct:
        result = await refresh_last_called(runtime.hass, login, EMAIL)
        assert result == (None if stalled else "throttled")
    else:
        runtime.worker.pending.append(activity.ActivityHint(ECHO, CUSTOMER, NOW))
        assert await runtime.worker.read_page() == []

    assert not runtime.account["last_called_api_lock"].locked()
    assert runtime.account["activity_backoff_reason"] == (
        "connection" if stalled else "throttled"
    )
    assert runtime.account["activity_429_backoff"] == (30 if stalled else 60)
    assert runtime.account["activity_backoff_until"] == (110 if stalled else 160)
    login.session.post.assert_awaited_once()
    limited.text.assert_not_awaited()
    if stalled:
        assert cancelled.is_set()
    else:
        limited.release.assert_called_once()
