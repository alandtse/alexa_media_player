"""Tests for dropping queued last_called hints that the history has overtaken.

A queued activity is a hint that a device was probably spoken to. These tests
cover the case where the hint never gets a history record of its own while a
device that pushed no hint (a Sonos pushes only the volume change) is the one
that was really spoken to.
"""

from custom_components.alexa_media import (
    _collect_new_voice_records,
    _drop_superseded_last_called_activity,
    _queue_last_called_activity,
    _remove_last_called_activity_entries_unless_renewed,
    _select_last_called_payload_from_records,
    _snapshot_last_called_activity_queue,
    _superseded_last_called_activity_keys,
)
from custom_components.alexa_media.const import LAST_CALLED_STALE_FUDGE_MS as FUDGE

SERIALS = {"ECHO_A", "ECHO_B", "SONOS"}
HINT_TS = 1_000_000


def _record(serial, ts, summary, utterance_type="GENERAL"):
    return {
        "deviceSerialNumber": serial,
        "creationTimestamp": ts,
        "description": {"summary": summary},
        "alexaResponse": None,
        "utteranceType": utterance_type,
    }


def _hint(serial, ts, customer_id="CUSTOMER"):
    return {
        "serial": serial,
        "customer_id": customer_id,
        "activity_ts": ts,
        "command": "PUSH_VOLUME_CHANGE",
    }


def test_unhinted_newer_record_is_not_selected_but_supersedes_the_hint():
    """A Sonos record cannot resolve an Echo hint, so the hint must be dropped.

    Regression: the stale Echo hint made update_last_called retry for the Echo
    three times before it read the Sonos record that was already in the history.
    """
    records = [_record("SONOS", HINT_TS + 60_000, "alexa check the washing")]
    queue = [_hint("ECHO_A", HINT_TS)]

    payload, resolved = _select_last_called_payload_from_records(
        records, queue, {}, SERIALS
    )
    superseded = _superseded_last_called_activity_keys(records, queue, SERIALS)

    assert payload is None
    assert resolved == set()
    assert superseded == {("ECHO_A", "CUSTOMER")}


def test_hint_waiting_for_its_own_record_is_kept():
    """History that is still behind the hint is the lag the retries exist for."""
    records = [_record("ECHO_B", HINT_TS - 60_000, "what time is it")]
    queue = [_hint("ECHO_A", HINT_TS)]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == set()


def test_record_inside_the_fudge_window_does_not_supersede():
    """Clock and ordering jitter must not drop a hint that may still resolve."""
    records = [_record("SONOS", HINT_TS + FUDGE, "alexa check the washing")]
    queue = [_hint("ECHO_A", HINT_TS)]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == set()

    records = [_record("SONOS", HINT_TS + FUDGE + 1, "alexa check the washing")]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == {
        ("ECHO_A", "CUSTOMER")
    }


def test_only_the_overtaken_hints_are_returned():
    """A fresh hint stays queued when an older one is overtaken."""
    records = [_record("SONOS", HINT_TS + 60_000, "alexa check the washing")]
    queue = [
        _hint("ECHO_A", HINT_TS),
        _hint("ECHO_B", HINT_TS + 61_000, customer_id=None),
    ]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == {
        ("ECHO_A", "CUSTOMER")
    }


def test_hint_without_a_timestamp_is_kept():
    """A hint with no timestamp cannot be ordered against the history."""
    records = [_record("SONOS", HINT_TS + 60_000, "alexa check the washing")]
    queue = [_hint("ECHO_A", 0), _hint("ECHO_B", None), {"serial": None}]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == set()


def test_records_that_are_not_voice_activity_do_not_supersede():
    """Only a record that could itself become last_called overtakes a hint."""
    later = HINT_TS + 60_000
    records = [
        "not a dict",
        _record("UNKNOWN", later, "other account device"),
        _record(None, later, "no serial"),
        _record("SONOS", later, "", utterance_type="WAKE_WORD_ONLY"),
        _record("SONOS", later, "arbitrated", utterance_type="DEVICE_ARBITRATION"),
        _record("SONOS", later, "timed out", utterance_type="ASR_TIMEOUT"),
        _record("SONOS", later, "scheduled action", utterance_type="ROUTINES_3P"),
        _record("SONOS", later, "   "),
        _record("SONOS", "not a number", "bad timestamp"),
        {"deviceSerialNumber": "SONOS", "creationTimestamp": later},
    ]
    queue = [_hint("ECHO_A", HINT_TS)]

    assert _superseded_last_called_activity_keys(records, queue, SERIALS) == set()


def test_empty_inputs_return_nothing():
    """No records or no queue means nothing to drop."""
    queue = [_hint("ECHO_A", HINT_TS)]
    records = [_record("SONOS", HINT_TS + 60_000, "alexa check the washing")]

    assert _superseded_last_called_activity_keys([], queue, SERIALS) == set()
    assert _superseded_last_called_activity_keys(None, queue, SERIALS) == set()
    assert _superseded_last_called_activity_keys(records, [], SERIALS) == set()
    assert _superseded_last_called_activity_keys(records, None, SERIALS) == set()


def _push(account, serial, ts, customer_id="CUSTOMER"):
    _queue_last_called_activity(
        account,
        device_serial=serial,
        customer_id=customer_id,
        activity_ts=ts,
        command="PUSH_VOLUME_CHANGE",
    )


def test_later_push_renews_a_hint_without_moving_its_earliest_timestamp():
    """The burst keeps its earliest timestamp; the newest push is tracked too."""
    account: dict = {}

    _push(account, "ECHO_A", 1_060_000)
    _push(account, "ECHO_A", 1_000_000)
    _push(account, "ECHO_A", 1_120_000)

    assert account["last_called_activity_queue"] == [
        {
            "serial": "ECHO_A",
            "customer_id": "CUSTOMER",
            "activity_ts": 1_000_000,
            "latest_activity_ts": 1_120_000,
            "pushes": 3,
            "command": "PUSH_VOLUME_CHANGE",
        }
    ]


def test_renewed_hint_is_judged_by_its_newest_push():
    """A device with an old unresolved hint is spoken to again.

    Its record has not reached the history yet, and another device has a record
    between the two pushes. The hint must be retried for, not dropped.
    """
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    _push(account, "ECHO_A", 1_120_000)
    snapshot = _snapshot_last_called_activity_queue(account)
    records = [_record("SONOS", 1_060_000, "alexa check the washing")]

    removed, still_pending = _drop_superseded_last_called_activity(
        account, records, snapshot, SERIALS
    )

    assert removed == set()
    assert still_pending is True
    assert [item["serial"] for item in account["last_called_activity_queue"]] == [
        "ECHO_A"
    ]


def test_push_during_the_history_request_keeps_its_queue_entry():
    """A push that arrives after the snapshot must still find its entry.

    Regression for review of #3783: the snapshot shows only the old hint, the
    history supersedes it, and a second push for the same device arrives while
    the history request is in flight.
    """
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    snapshot = _snapshot_last_called_activity_queue(account)
    _push(account, "ECHO_A", 1_120_000)
    records = [_record("SONOS", 1_060_000, "alexa check the washing")]

    removed, still_pending = _drop_superseded_last_called_activity(
        account, records, snapshot, SERIALS
    )

    assert removed == set()
    assert still_pending is False
    assert account["last_called_activity_queue"] == [
        {
            "serial": "ECHO_A",
            "customer_id": "CUSTOMER",
            "activity_ts": 1_000_000,
            "latest_activity_ts": 1_120_000,
            "pushes": 2,
            "command": "PUSH_VOLUME_CHANGE",
        }
    ]


def test_superseded_hint_without_a_second_push_is_removed():
    """The same sequence without the second push drops the stale hint."""
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    snapshot = _snapshot_last_called_activity_queue(account)
    records = [_record("SONOS", 1_060_000, "alexa check the washing")]

    removed, still_pending = _drop_superseded_last_called_activity(
        account, records, snapshot, SERIALS
    )

    assert removed == {("ECHO_A", "CUSTOMER")}
    assert still_pending is False
    assert account["last_called_activity_queue"] == []


def test_drop_keeps_entries_that_are_not_superseded():
    """A fresh hint on another device stays queued and keeps the retry going."""
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    _push(account, "ECHO_B", 1_061_000)
    snapshot = _snapshot_last_called_activity_queue(account)
    records = [_record("SONOS", 1_060_000, "alexa check the washing")]

    removed, still_pending = _drop_superseded_last_called_activity(
        account, records, snapshot, SERIALS
    )

    assert removed == {("ECHO_A", "CUSTOMER")}
    assert still_pending is True
    assert [item["serial"] for item in account["last_called_activity_queue"]] == [
        "ECHO_B"
    ]


def test_refresh_fallback_removal_keeps_a_renewed_entry():
    """The fallback clears the snapshot's hints, but not one pushed again since."""
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    _push(account, "ECHO_B", 1_000_500)
    snapshot = _snapshot_last_called_activity_queue(account)
    _push(account, "ECHO_B", 1_120_000)
    keys = {("ECHO_A", "CUSTOMER"), ("ECHO_B", "CUSTOMER")}

    removed = _remove_last_called_activity_entries_unless_renewed(
        account, snapshot, keys
    )

    assert removed == {("ECHO_A", "CUSTOMER")}
    assert [item["serial"] for item in account["last_called_activity_queue"]] == [
        "ECHO_B"
    ]
    assert (
        _remove_last_called_activity_entries_unless_renewed(account, snapshot, set())
        == set()
    )


def test_push_without_a_timestamp_renews_a_hint():
    """A renewing push with no timestamp makes the hint impossible to order.

    The old push must not be used to call the hint stale: the device was pushed
    again, only without a time to compare against the history.
    """
    account: dict = {}
    _push(account, "ECHO_A", 1_000_000)
    _push(account, "ECHO_A", None)
    snapshot = _snapshot_last_called_activity_queue(account)
    records = [_record("SONOS", 1_060_000, "alexa check the washing")]

    removed, still_pending = _drop_superseded_last_called_activity(
        account, records, snapshot, SERIALS
    )

    assert removed == set()
    assert still_pending is True
    assert account["last_called_activity_queue"][0]["activity_ts"] == 1_000_000

    _push(account, "ECHO_A", 1_120_000)

    assert account["last_called_activity_queue"][0]["latest_activity_ts"] == 1_120_000


def test_voice_triggered_routine_does_not_replace_last_called():
    """A newer routine target is not a spoken command or a Voice Command event."""
    voice = _record("ECHO_A", HINT_TS, "good night", "GENERAL")
    routine = _record("ECHO_B", HINT_TS + 3550, "scheduled action", "ROUTINES_3P")
    queue = [_hint("ECHO_A", HINT_TS), _hint("ECHO_B", HINT_TS + 3550)]

    payload, resolved = _select_last_called_payload_from_records(
        [routine, voice], queue, {}, SERIALS
    )
    assert payload == {
        "serialNumber": "ECHO_A",
        "timestamp": HINT_TS,
        "summary": "good night",
        "response": None,
    }
    assert resolved == {("ECHO_A", "CUSTOMER")}
    assert _collect_new_voice_records(
        [routine, voice], HINT_TS - 1, HINT_TS + 3550, SERIALS
    ) == [
        {
            "serial": "ECHO_A",
            "timestamp": HINT_TS,
            "summary": "good night",
            "response": None,
        }
    ]


def test_routine_only_page_is_not_voice_activity():
    routine = _record("ECHO_A", HINT_TS, "scheduled action", "ROUTINES_3P")
    queue = [_hint("ECHO_A", HINT_TS)]
    assert _select_last_called_payload_from_records([routine], queue, {}, SERIALS) == (
        None,
        set(),
    )
    assert _collect_new_voice_records([routine], HINT_TS - 1, HINT_TS, SERIALS) == []
