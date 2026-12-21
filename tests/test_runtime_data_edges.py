"""Edge-case tests for the AlexaRuntimeData mapping facade and helpers."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from homeassistant.const import CONF_EMAIL, CONF_URL
import pytest

from custom_components.alexa_media.runtime_data import AlexaRuntimeData


def test_email_and_url_fallbacks():
    """Identity properties fall back to the login and then to empty strings."""
    login = SimpleNamespace(email="login@example.com", url="amazon.co.uk")
    runtime = AlexaRuntimeData(login_obj=login)
    assert runtime.email == "login@example.com"
    assert runtime.url == "amazon.co.uk"

    runtime["login_obj"] = SimpleNamespace(email=None, url="")
    assert runtime.email == ""
    assert runtime.url == ""

    bare = AlexaRuntimeData()
    assert bare.email == ""
    assert bare.url == ""

    # A missing/empty stored email falls back to the login email.
    entry = SimpleNamespace(data={CONF_EMAIL: "", CONF_URL: "amazon.de"}, options={})
    with_login = AlexaRuntimeData(login_obj=login, config_entry=entry)
    assert with_login.email == "login@example.com"
    assert with_login.url == "amazon.co.uk"

    # Without a login the entry URL is used even though there is no login yet.
    entry_only = AlexaRuntimeData(config_entry=entry)
    assert entry_only.url == "amazon.de"


def test_mapping_update_values_and_extra_contains():
    """update/values include typed and extra keys, including deleted keys."""
    runtime = AlexaRuntimeData()
    runtime.update({"coordinator": "coord", "platform_value": {"a": 1}})
    assert runtime.coordinator == "coord"
    assert runtime["platform_value"] == {"a": 1}
    assert "platform_value" in runtime
    assert 123 not in runtime

    values = list(runtime.values())
    assert "coord" in values
    assert {"a": 1} in values
    assert len(values) == len(list(runtime.keys()))

    del runtime["setup_alexa"]
    assert "setup_alexa" not in list(runtime.keys())
    assert "setup_alexa" not in dict(runtime.items())
    assert runtime.get("setup_alexa") is None
    assert len(list(runtime.values())) == len(list(runtime.keys()))


def test_direct_assignment_updates_mirrored_extra_key():
    """Direct attribute assignment keeps an existing extra key in sync."""
    runtime = AlexaRuntimeData()
    runtime["platform_value"] = 1
    runtime.platform_value = 2
    assert runtime["platform_value"] == 2
    assert runtime.extra["platform_value"] == 2

    # Assigning a typed field after deletion makes it visible again.
    runtime["http2error"] = 7
    del runtime["http2error"]
    assert "http2error" not in runtime
    runtime.http2error = 9
    assert runtime["http2error"] == 9
    assert runtime.http2error == 9


def test_delete_extra_and_unknown_keys():
    """Deleting extra or already-removed keys behaves like a dict."""
    runtime = AlexaRuntimeData()
    runtime["platform_value"] = 1
    del runtime["platform_value"]
    assert "platform_value" not in runtime
    with pytest.raises(KeyError):
        del runtime["platform_value"]
    with pytest.raises(KeyError):
        del runtime["never_set"]

    runtime["setup_alexa"] = MagicMock()
    del runtime["setup_alexa"]
    with pytest.raises(KeyError):
        del runtime["setup_alexa"]


def test_pop_unknown_key_paths():
    """pop raises without a default and returns the default when provided."""
    runtime = AlexaRuntimeData()
    with pytest.raises(KeyError):
        runtime.pop("never_set")
    assert runtime.pop("never_set", "fallback") == "fallback"

    runtime["platform_value"] = 5
    assert runtime.pop("platform_value") == 5
    assert "platform_value" not in runtime


def test_get_device_dict_list_and_missing_variants():
    """get_device resolves dict, list-of-dicts and list-of-objects storage."""
    runtime = AlexaRuntimeData()
    runtime.devices["media_player"]["dict-serial"] = {"serialNumber": "dict-serial"}
    assert runtime.get_device("media_player", "dict-serial") == {
        "serialNumber": "dict-serial"
    }
    assert runtime.get_device("media_player", "missing") is None
    assert runtime.get_device("unknown", "serial") is None

    object_device = SimpleNamespace(serialNumber="object-serial", name="Echo")
    dict_device = {"serialNumber": "list-dict-serial", "name": "Dot"}
    runtime.devices["light"] = [
        "not-a-device",
        SimpleNamespace(name="no serial"),
        SimpleNamespace(serialNumber=None),
        dict_device,
        object_device,
    ]
    assert runtime.get_device("light", "list-dict-serial") is dict_device
    assert runtime.get_device("light", "object-serial") is object_device
    assert runtime.get_device("light", "absent") is None

    runtime.devices["weird"] = "not a collection"
    assert runtime.get_device("weird", "anything") is None


def test_get_entity_dict_list_and_missing_variants():
    """get_entity resolves dicts and entity lists by unique_id or serial."""
    runtime = AlexaRuntimeData()
    runtime.entities["media_player"]["dict-key"] = "entity"
    assert runtime.get_entity("media_player", "dict-key") == "entity"
    assert runtime.get_entity("media_player", "missing") is None
    assert runtime.get_entity("unknown", "key") is None

    by_unique_id = SimpleNamespace(unique_id="uid-1", serial="serial-1")
    by_serial = SimpleNamespace(serial="serial-2")
    runtime.entities["select"] = [
        SimpleNamespace(name="plain"),
        by_serial,
        by_unique_id,
    ]
    assert runtime.get_entity("select", "uid-1") is by_unique_id
    assert runtime.get_entity("select", "serial-2") is by_serial
    assert runtime.get_entity("select", "absent") is None

    runtime.entities["weird"] = 42
    assert runtime.get_entity("weird", "anything") is None


def test_add_listener_appends_callback():
    """Listeners are stored for cleanup."""
    runtime = AlexaRuntimeData()
    unsub = MagicMock()
    runtime.add_listener(unsub)
    assert runtime.listeners == [unsub]
