"""Edge-case tests for diagnostics.py helpers and entry points."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import pytest

from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.diagnostics import (
    _find_coordinators,
    _get_safe_config_entry_title,
    _maybe_keys,
    _maybe_len,
    _obfuscate_title_with_email,
    _runtime_get,
    _runtime_has,
    _runtime_keys,
    _safe_dt,
    _sample_names,
    _summarize_amp_domain,
    _summarize_amp_entry_runtime,
    _summarize_coordinator,
    _summarize_coordinator_data,
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)


class FakeCoordinator(DataUpdateCoordinator):
    """A DataUpdateCoordinator subclass that avoids host fixture construction."""

    def __init__(self, **attrs):
        for key, value in attrs.items():
            setattr(self, key, value)


class BadKeysMapping(Mapping):
    """Mapping whose keys() fails."""

    def __init__(self):
        self._data = {"a": 1}

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def keys(self):
        raise TypeError("cannot read keys")


def test_safe_dt_serializes_only_datetimes():
    stamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert _safe_dt(stamp) == stamp.isoformat()
    assert _safe_dt("2026-01-02") is None
    assert _safe_dt(None) is None


def test_maybe_len_for_containers_and_others():
    assert _maybe_len([1, 2]) == 2
    assert _maybe_len((1, 2, 3)) == 3
    assert _maybe_len({"a": 1}) == 1
    assert _maybe_len({1, 2, 3, 4}) == 4
    assert _maybe_len("abcd") is None
    assert _maybe_len(None) is None


def test_maybe_keys_email_hide_failure_falls_back_to_obfuscation(monkeypatch):
    monkeypatch.setitem(sys.modules, "alexapy", None)
    keys = _maybe_keys({"daniel@example.com": 1})
    assert keys == ["da...om"]


def test_maybe_keys_email_hide_value_error_falls_back(monkeypatch):
    def _boom(_value):
        raise ValueError("bad email")

    monkeypatch.setitem(sys.modules, "alexapy", SimpleNamespace(hide_email=_boom))
    assert _maybe_keys({"daniel@example.com": 1}) == ["da...om"]


def test_maybe_keys_returns_none_when_keys_raise():
    assert _maybe_keys(BadKeysMapping()) is None


def test_sample_names_from_mapping_and_objects():
    val = {
        "one": {"name": "Kitchen"},
        "two": {"friendlyName": "Office"},
        "three": SimpleNamespace(name="Bedroom"),
        "four": {"name": ""},
        "five": SimpleNamespace(name=123),
    }
    assert _sample_names(val) == ["Kitchen", "Office", "Bedroom"]


def test_sample_names_breaks_at_limit_for_mapping():
    consumed = []

    class RecordingDict(dict):
        def values(self):
            for value in super().values():
                consumed.append(value)
                yield value

    val = RecordingDict({index: {"title": f"Room {index}"} for index in range(10)})
    assert _sample_names(val, limit=2) == ["Room 0", "Room 1"]
    assert consumed == [{"title": "Room 0"}, {"title": "Room 1"}]


def test_sample_names_list_limit_and_empty():
    items = [{"deviceName": f"D{index}"} for index in range(10)]
    assert _sample_names(items, limit=3) == ["D0", "D1", "D2"]
    assert _sample_names([{"name": ""}, object()]) is None
    assert _sample_names(("first", SimpleNamespace(name="Tuple"))) == ["Tuple"]
    assert _sample_names("not a container") is None
    assert _sample_names({}) is None


def test_find_coordinators_handles_cycles_and_sets():
    coordinator = FakeCoordinator(name="cycle")
    cycle = []
    cycle.append(cycle)
    tree = {"cycle": cycle, "set": {("tuple", coordinator)}}
    found = _find_coordinators(tree)
    assert found == [coordinator]


@dataclass
class _FieldHolder:
    good: object
    bad: int = 0

    def __getattribute__(self, name):
        if name == "bad":
            raise AttributeError("unreadable")
        return object.__getattribute__(self, name)


@dataclass
class _DataclassHolder:
    nested: object


@dataclass(slots=True)
class _SlottedHolder:
    nested: object


def test_find_coordinators_walks_dataclass_fields_and_skips_unreadable():
    coordinator = FakeCoordinator(name="dataclass")
    found = _find_coordinators(_FieldHolder(good=coordinator))
    assert found == [coordinator]


def test_find_coordinators_dataclass_fields_failure_falls_back_to_vars(monkeypatch):
    coordinator = FakeCoordinator(name="fallback")
    monkeypatch.setattr(
        "custom_components.alexa_media.diagnostics.fields",
        MagicMock(side_effect=ValueError("bad fields")),
    )
    found = _find_coordinators(_DataclassHolder(nested=[coordinator]))
    assert found == [coordinator]


def test_find_coordinators_slotted_dataclass_fallback_failure_is_ignored(monkeypatch):
    coordinator = FakeCoordinator(name="slotted")
    monkeypatch.setattr(
        "custom_components.alexa_media.diagnostics.fields",
        MagicMock(side_effect=TypeError("bad fields")),
    )
    assert _find_coordinators(_SlottedHolder(nested=coordinator)) == []


def test_summarize_coordinator_data_mapping_variants():
    stamp = datetime(2026, 5, 6, 7, 8, 9, tzinfo=timezone.utc)
    data = {
        1: {"name": "one"},
        "account": [1, 2],
        "login": "abc",
        "last_called": {"timestamp": stamp, "summary": "Last"},
        "devices": [
            {"friendlyName": "Kitchen"},
            SimpleNamespace(name="Hall"),
        ],
    }
    summary = _summarize_coordinator_data(data)
    assert summary["data_key_count"] == 5
    assert summary["data_key_types_sample"][0] == "int"
    assert summary["data_value_types_sample"][0] == "dict"
    assert summary["account_count"] == 2
    assert summary["login_count"] is None
    assert summary["last_called"] == {
        "timestamp": stamp.isoformat(),
        "summary": "Last",
    }
    assert summary["devices_sample_names"] == ["Kitchen", "Hall"]


def test_summarize_coordinator_data_mapping_fallbacks():
    summary = _summarize_coordinator_data(
        {
            "last_called": {"timestamp": "raw-time", "summary": "x"},
            "players": [{"name": "Living Room"}],
        }
    )
    assert summary["last_called"]["timestamp"] == "raw-time"
    assert summary["players_sample_names"] == ["Living Room"]
    assert "last_called" not in _summarize_coordinator_data({"last_called": None})


def test_summarize_coordinator_data_lists_scalars_and_empty():
    assert _summarize_coordinator_data([{"name": "A"}]) == {
        "data_len": 1,
        "sample_names": ["A"],
    }
    assert _summarize_coordinator_data(("no names",)) == {"data_len": 1}
    assert _summarize_coordinator_data("scalar") == {"data_type": "str"}
    assert _summarize_coordinator_data(None) == {}


def test_summarize_coordinator_all_fields():
    when = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    coordinator = SimpleNamespace(
        name="amp",
        last_update_success=False,
        last_exception=ValueError("boom"),
        update_interval=timedelta(seconds=30),
        last_update=when,
        data=["unused"],
    )
    summary = _summarize_coordinator(coordinator)
    assert summary == {
        "name": "amp",
        "last_update_success": False,
        "has_exception": True,
        "last_exception_type": "ValueError",
        "update_interval": "0:00:30",
        "last_update": when.isoformat(),
        "data_summary": {"data_len": 1},
    }

    minimal = SimpleNamespace()
    minimal_summary = _summarize_coordinator(minimal)
    assert minimal_summary["has_exception"] is False
    assert minimal_summary["last_exception_type"] is None
    assert minimal_summary["update_interval"] is None
    assert minimal_summary["last_update"] is None


def test_summarize_coordinator_data_error_path(monkeypatch):
    monkeypatch.setattr(
        "custom_components.alexa_media.diagnostics._summarize_coordinator_data",
        MagicMock(side_effect=RuntimeError("boom")),
    )
    summary = _summarize_coordinator(SimpleNamespace(data={}))
    assert summary["data_summary_error"] == "RuntimeError"
    assert summary["data_summary_error_present"] is True


def test_runtime_helpers_on_mappings_and_objects():
    mapping = {"a": 1}
    assert _runtime_has(mapping, "a") is True
    assert _runtime_has(mapping, "b") is False
    assert _runtime_get(mapping, "a") == 1
    assert isinstance(_runtime_keys(mapping), list)

    obj = SimpleNamespace(a=2)
    assert _runtime_has(obj, "a") is True
    assert _runtime_get(obj, "a") == 2
    assert _runtime_get(obj, "b") is None
    assert _runtime_keys(obj) is None


@dataclass
class _RuntimeRecord:
    devices: list
    _private: str = "hidden"


def test_summarize_amp_entry_runtime_none_and_non_dataclass():
    assert _summarize_amp_entry_runtime(None) == {"present": False}
    out = _summarize_amp_entry_runtime(SimpleNamespace(devices=[]))
    assert out["present"] is True
    assert out["runtime_type"] == "SimpleNamespace"
    assert "runtime_keys" not in out


def test_summarize_amp_entry_runtime_dataclass_keys_and_device_samples():
    runtime = _RuntimeRecord(devices=[{"friendlyName": "Kitchen"}])
    out = _summarize_amp_entry_runtime(runtime)
    assert out["runtime_keys"] == ["devices"]
    assert out["devices_count"] == 1
    assert out["devices_sample_names"] == ["Kitchen"]


def test_summarize_amp_entry_runtime_mapping_device_samples():
    out = _summarize_amp_entry_runtime({"devices": [{"name": "Kitchen"}]})
    assert out["runtime_keys"] == ["de...es"]
    assert out["devices_count"] == 1
    assert out["devices_sample_names"] == ["Kitchen"]


def test_obfuscate_title_with_email_passthroughs():
    assert _obfuscate_title_with_email(None, "a@b.com") is None
    assert _obfuscate_title_with_email("Title", None) == "Title"
    assert _obfuscate_title_with_email("Title", "") == "Title"


def test_obfuscate_title_with_email_import_failure(monkeypatch):
    monkeypatch.setitem(sys.modules, "alexapy", None)
    assert (
        _obfuscate_title_with_email("Alexa (daniel@example.com)", "daniel@example.com")
        == "Alexa (da...om)"
    )


def test_get_safe_config_entry_title_uses_email(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "alexapy",
        SimpleNamespace(hide_email=lambda _value: "h***@example.com"),
    )
    entry = SimpleNamespace(
        title="Alexa (daniel@example.com)", data={"email": "daniel@example.com"}
    )
    assert _get_safe_config_entry_title(entry) == "Alexa (h***@example.com)"


def test_summarize_amp_domain_none_and_non_mapping():
    entry = SimpleNamespace(title="", data={}, entry_id="id", options={})
    assert _summarize_amp_domain(None, entry) == {
        "domain_data_present": False,
        "domain_data_type": None,
    }
    assert _summarize_amp_domain("nope", entry) == {
        "domain_data_present": True,
        "domain_data_type": "str",
    }


def test_summarize_amp_domain_mapping_buckets_and_hints(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "alexapy",
        SimpleNamespace(hide_email=lambda _value: "h***@example.com"),
    )
    title = "Alexa Media Player (daniel@example.com)"
    entry = SimpleNamespace(
        title=title,
        data={"email": "daniel@example.com"},
        entry_id="entry-1",
        options={},
    )
    domain_data = {
        "account": {"id-1": {"name": "Primary"}},
        "accounts": [{"title": "Second"}],
        "logins": ["daniel@example.com"],
        "entry-1": {"anything": True},
        title: {"anything": True},
    }
    out = _summarize_amp_domain(domain_data, entry)
    assert out["domain_data_present"] is True
    assert out["domain_data_type"] == "dict"
    assert out["domain_keys"] == ["Al...m)", "ac...nt", "ac...ts", "en...-1", "lo...ns"]
    assert "daniel@example.com" not in str(out["domain_keys"])
    assert out["account_type"] == "dict"
    assert out["account_len"] == 1
    assert out["account_sample_names"] == ["Primary"]
    assert out["accounts_sample_names"] == ["Second"]
    assert out["logins_len"] == 1
    assert "logins_sample_names" not in out
    assert "daniel@example.com" not in str(out)
    assert out["entry_title_hint"] == "Alexa Media Player (h***@example.com)"
    assert out["has_entry_id_key"] is True
    assert out["has_title_key"] is True


def test_summarize_amp_domain_without_title_or_entry_keys():
    entry = SimpleNamespace(title="", data={}, entry_id="entry-1", options={})
    out = _summarize_amp_domain({}, entry)
    assert out["entry_title_hint"] == ""
    assert out["has_entry_id_key"] is False
    assert out["has_title_key"] is False


@pytest.mark.asyncio
async def test_config_entry_diagnostics_discovers_runtime_coordinator():
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    coordinator = FakeCoordinator(
        name="runtime",
        last_update_success=True,
        last_exception=None,
        update_interval=None,
        last_update=when,
        data={"devices": [{"friendlyName": "Kitchen"}]},
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="AMP",
        domain=DOMAIN,
        version=1,
        minor_version=2,
        data={},
        options={},
        runtime_data={"coordinator": coordinator},
    )
    hass = MagicMock()
    hass.data = {DOMAIN: {}}

    out = await async_get_config_entry_diagnostics(hass, entry)

    account = out["account"]
    assert account["searched_for_coordinators_in"] == ["entry.runtime_data"]
    assert account["coordinator_count"] == 1
    summary = account["coordinators"][0]
    assert summary["name"] == "runtime"
    assert summary["data_summary"]["devices_sample_names"] == ["Kitchen"]
    assert account["amp_entry_runtime_summary"]["runtime_type"] == "mapping"


@pytest.mark.asyncio
async def test_config_entry_diagnostics_searches_domain_data_after_empty_runtime():
    coordinator = FakeCoordinator(name="domain", data=None)
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="AMP",
        domain=DOMAIN,
        version=1,
        minor_version=0,
        data={},
        options={},
        runtime_data={"config_entry": "not a coordinator"},
    )
    hass = MagicMock()
    hass.data = {DOMAIN: {"nested": [coordinator]}}

    out = await async_get_config_entry_diagnostics(hass, entry)

    account = out["account"]
    assert account["searched_for_coordinators_in"] == [
        "entry.runtime_data",
        "hass.data[DOMAIN]",
    ]
    assert account["coordinator_count"] == 1
    assert account["coordinators"][0]["name"] == "domain"


@pytest.mark.asyncio
async def test_config_entry_diagnostics_without_domain_data():
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="AMP",
        domain=DOMAIN,
        version=1,
        minor_version=0,
        data={},
        options={},
    )
    hass = MagicMock()
    hass.data = {}

    out = await async_get_config_entry_diagnostics(hass, entry)

    assert out["account"]["coordinator_count"] == 0
    assert out["account"]["amp_domain_summary"]["domain_data_present"] is False


@pytest.mark.asyncio
async def test_device_diagnostics_serial_fallback_when_alexapy_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "alexapy", None)
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="AMP",
        domain=DOMAIN,
        version=1,
        minor_version=0,
        data={},
        options={},
    )
    device = SimpleNamespace(
        id="short",
        name="Echo",
        name_by_user=None,
        manufacturer="Amazon",
        model="Echo",
        sw_version="1",
        serial_number="G090X01234567890",
        identifiers={("alexa_media", "identifier_ABCDEFGH")},
        via_device_id=None,
    )

    out = await async_get_device_diagnostics(MagicMock(), entry, device)

    assert out["device"]["serial_number"] == "G0...90"
    assert out["device"]["id"] == "sh...rt"
    assert out["device"]["via_device_id"] == "****"
    assert out["device"]["identifiers"] == [("alexa_media", "id...GH")]
