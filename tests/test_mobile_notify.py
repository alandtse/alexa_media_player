"""Keep unverified Android notifications out of legacy target resolution."""

from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.alexa_media import notify
from custom_components.alexa_media.mobile_app import MobilePlayback


def test_mobile_not_a_notify_destination(monkeypatch):
    echo = SimpleNamespace(
        entity_id="media_player.echo",
        unique_id="echo",
        device_name="Shared",
        device_serial_number="echo",
    )
    android = SimpleNamespace(
        entity_id="media_player.phone",
        unique_id="phone",
        device_name="Shared",
        device_serial_number="phone",
        _mobile_playback=MobilePlayback(),
    )
    account = {"entities": {"media_player": {"echo": echo, "phone": android}}}
    monkeypatch.setattr(notify, "iter_accounts", lambda _: [("email", account)])
    service = notify.AlexaNotificationService(Mock())
    service.last_called = False
    assert service.devices == [echo]
    assert service.targets == {"echo": "echo"}
    assert service.convert(["Shared"], type_="serialnumbers", filter_matches=True) == [
        "echo"
    ]
    assert service.convert(["phone"], filter_matches=True) == []
