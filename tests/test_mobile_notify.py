"""Verify operation-specific notification eligibility for Android endpoints."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.alexa_media import notify
from custom_components.alexa_media.mobile_app import MobilePlayback


@pytest.fixture
def endpoints(monkeypatch):
    def player(name, serial, mobile=None):
        return SimpleNamespace(
            entity_id=f"media_player.{name}",
            unique_id=serial,
            device_name=name,
            device_serial_number=serial,
            _mobile_playback=mobile,
            available=True,
            extra_state_attributes={"last_called": mobile is not None},
            cluster_members=[],
            async_send_tts=AsyncMock(),
            async_send_mobilepush=AsyncMock(),
            async_send_announcement=AsyncMock(),
            async_send_dropin_notification=AsyncMock(),
            async_set_last_message=Mock(),
        )

    echo = player("echo", "echo")
    android = player("phone", "phone", MobilePlayback())
    account = {
        "entities": {"media_player": {"echo": echo, "phone": android}},
        "options": {},
    }
    monkeypatch.setattr(notify, "iter_accounts", lambda _: [("email", account)])
    hass = Mock()
    hass.states.get.return_value = None
    service = notify.AlexaNotificationService(hass)
    return service, echo, android


def test_mobile_notify_destination(endpoints):
    service, echo, android = endpoints
    service.last_called = False
    assert service.devices == [echo, android]
    assert service.targets == {"echo": "echo", "phone": "phone"}
    assert service.convert(["phone"], filter_matches=True) == [android]
    service.last_called = True
    assert list(service.targets.values()).count("phone") == 2


@pytest.mark.parametrize(
    ("kind", "method"),
    [("tts", "async_send_tts"), ("push", "async_send_mobilepush")],
)
async def test_android_verified_notification(endpoints, kind, method):
    service, echo, android = endpoints
    await service.async_send_message(
        "Hello", target=[android.entity_id], data={"type": kind}
    )
    getattr(android, method).assert_awaited_once()
    getattr(echo, method).assert_not_awaited()


async def test_unverified_mobile_targets_excluded_from_announcement(endpoints):
    service, echo, android = endpoints
    await service.async_send_message(
        "Hello", target=[echo.entity_id, android.entity_id], data={"type": "announce"}
    )
    echo.async_send_announcement.assert_awaited_once()
    assert echo.async_send_announcement.call_args.kwargs["targets"] == ["echo"]
    android.async_send_announcement.assert_not_awaited()
    await service.async_send_message(
        "Hello", target=[android.entity_id], data={"type": "dropin_notification"}
    )
    android.async_send_dropin_notification.assert_not_awaited()


async def test_push_only_once_per_account(endpoints):
    service, echo, android = endpoints
    await service.async_send_message(
        "Hello", target=[echo.entity_id, android.entity_id], data={"type": "push"}
    )
    echo.async_send_mobilepush.assert_awaited_once()
    android.async_send_mobilepush.assert_not_awaited()
