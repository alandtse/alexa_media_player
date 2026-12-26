"""Verify operation-specific notification eligibility for Alexa mobile apps."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.alexa_media import notify
from custom_components.alexa_media.mobile_app import ANDROID_TYPE, REGISTRATION_TYPE


@pytest.fixture(params=[ANDROID_TYPE, REGISTRATION_TYPE], ids=["android", "ios"])
def endpoints(monkeypatch, request):
    def player(name, serial, mobile_type=None):
        return SimpleNamespace(
            entity_id=f"media_player.{name}",
            unique_id=serial,
            device_name=name,
            device_serial_number=serial,
            _device_type=mobile_type,
            available=True,
            extra_state_attributes={"last_called": mobile_type is not None},
            cluster_members=[],
            async_send_tts=AsyncMock(),
            async_send_mobilepush=AsyncMock(),
            async_send_announcement=AsyncMock(),
            async_send_dropin_notification=AsyncMock(),
            async_set_last_message=Mock(),
        )

    echo = player("echo", "echo")
    mobile = player("phone", "phone", request.param)
    account = {
        "entities": {"media_player": {"echo": echo, "phone": mobile}},
        "options": {},
    }
    monkeypatch.setattr(notify, "iter_accounts", lambda _: [("email", account)])
    hass = Mock()
    hass.states.get.return_value = None
    service = notify.AlexaNotificationService(hass)
    return service, echo, mobile


def test_mobile_notify_destination(endpoints):
    service, echo, mobile = endpoints
    service.last_called = False
    assert service.devices == [echo, mobile]
    assert service.targets == {"echo": "echo", "phone": "phone"}
    assert service.convert(["phone"], filter_matches=True) == [mobile]
    service.last_called = True
    assert list(service.targets.values()).count("phone") == 2


async def test_mobile_push(endpoints):
    service, echo, mobile = endpoints
    await service.async_send_message(
        "Hello", target=[mobile.entity_id], data={"type": "push"}
    )
    mobile.async_send_mobilepush.assert_awaited_once()
    echo.async_send_mobilepush.assert_not_awaited()


@pytest.mark.parametrize("kind", ["tts", "announce", "dropin_notification", None])
@pytest.mark.parametrize("mixed", [False, True])
async def test_mobile_rejects_unsupported_notifications(endpoints, kind, mixed):
    service, echo, mobile = endpoints
    targets = [echo.entity_id, mobile.entity_id] if mixed else [mobile.entity_id]
    data = {"type": kind} if kind else {}
    with pytest.raises(ServiceValidationError, match="Use type: push instead"):
        await service.async_send_message("Hello", target=targets, data=data)
    for player in (echo, mobile):
        player.async_send_tts.assert_not_called()
        player.async_send_announcement.assert_not_called()
        player.async_send_dropin_notification.assert_not_called()
        player.async_send_mobilepush.assert_not_called()
        player.async_set_last_message.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "method"),
    [("tts", "async_send_tts"), ("announce", "async_send_announcement")],
)
async def test_echo_spoken_notifications_unchanged(endpoints, kind, method):
    service, echo, mobile = endpoints
    await service.async_send_message(
        "Hello", target=[echo.entity_id], data={"type": kind}
    )
    getattr(echo, method).assert_awaited_once()
    getattr(mobile, method).assert_not_called()


async def test_push_preserves_explicit_targets(endpoints):
    service, echo, mobile = endpoints
    await service.async_send_message(
        "Hello", target=[echo.entity_id, mobile.entity_id], data={"type": "push"}
    )
    echo.async_send_mobilepush.assert_awaited_once()
    mobile.async_send_mobilepush.assert_awaited_once()


async def test_mobile_hidden_in_group_is_rejected(endpoints):
    service, echo, mobile = endpoints
    service.hass.states.get.side_effect = lambda entity_id: (
        SimpleNamespace(attributes={"entity_id": [echo.entity_id, mobile.entity_id]})
        if entity_id == "media_player.group"
        else None
    )
    with pytest.raises(ServiceValidationError, match="Use type: push instead"):
        await service.async_send_message(
            "Hello", target=["media_player.group"], data={"type": "announce"}
        )
    echo.async_send_announcement.assert_not_called()
    mobile.async_send_announcement.assert_not_called()
