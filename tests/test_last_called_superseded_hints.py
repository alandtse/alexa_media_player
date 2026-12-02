"""Tests for dropping queued last_called hints that the history has overtaken.

A queued activity is a hint that a device was probably spoken to. These tests
cover the case where the hint never gets a history record of its own while a
device that pushed no hint (a Sonos pushes only the volume change) is the one
that was really spoken to.
"""

from custom_components.alexa_media import (
    _select_last_called_payload_from_records,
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
