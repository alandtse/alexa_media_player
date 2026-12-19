"""Edge-case tests for the Alexa notification service."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.notify import SERVICE_NOTIFY
import pytest
from runtime_test_helpers import install_account
import voluptuous as vol

from custom_components.alexa_media import (
    helpers as helpers_module,
    notify as notify_module,
)
from custom_components.alexa_media.const import (
    CONF_QUEUE_DELAY,
    DATA_ALEXAMEDIA,
    DEFAULT_QUEUE_DELAY,
    DOMAIN,
    NOTIFY_URL,
)
from custom_components.alexa_media.notify import AlexaNotificationService

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "SERIAL1"


class FakeEntity:
    """Small network-free stand-in for an Amazon media player entity."""

    def __init__(
        self,
        entity_id="media_player.kitchen",
        unique_id="uid-kitchen",
        serial=SERIAL,
        device_name="Kitchen Echo",
        available=True,
        attrs=None,
        cluster_members=(),
    ):
        self.entity_id = entity_id
        self.unique_id = unique_id
        self.device_serial_number = serial
        self.device_name = device_name
        self.available = available
        self.extra_state_attributes = attrs or {}
        self.cluster_members = list(cluster_members)
        self.async_set_last_message = MagicMock()
        self.async_send_tts = AsyncMock()
        self.async_send_announcement = AsyncMock()
        self.async_send_mobilepush = AsyncMock()
        self.async_send_dropin_notification = AsyncMock()


def make_service_with_player(player=None, options=None):
    """Create a notification service with one optional fake player."""
    hass = MagicMock()
    hass.states.get.return_value = None
    media_players = {}
    if player is not None:
        media_players[player.device_serial_number] = player
    install_account(
        hass,
        EMAIL,
        {
            "entities": {"media_player": media_players},
            "options": options if options is not None else {},
        },
    )
    return AlexaNotificationService(hass), hass


# =============================================================================
# Service setup and unload
# =============================================================================


@pytest.mark.asyncio
async def test_async_get_service_waits_for_unloaded_media_players():
    """Setup retries until every known media player entity is loaded."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    install_account(
        hass,
        EMAIL,
        {
            "devices": {"media_player": {"SERIAL1": {"deviceFamily": "ECHO"}}},
            "entities": {"media_player": {}},
        },
    )

    sleep = AsyncMock()
    with patch.object(helpers_module, "asyncio", SimpleNamespace(sleep=sleep)):
        result = await notify_module.async_get_service(hass, {})

    assert result is False
    assert [call.args[0] for call in sleep.await_args_list] == [4, 8, 16, 32]
    assert "notify_service" not in hass.data[DATA_ALEXAMEDIA]


@pytest.mark.asyncio
async def test_async_get_service_creates_service_when_loaded():
    """Setup stores the notification service once devices are loaded."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    install_account(
        hass,
        EMAIL,
        {
            "devices": {"media_player": {"SERIAL1": {"deviceFamily": "ECHO"}}},
            "entities": {"media_player": {"SERIAL1": MagicMock()}},
        },
    )

    service = await notify_module.async_get_service(hass, {})

    assert isinstance(service, AlexaNotificationService)
    assert hass.data[DATA_ALEXAMEDIA]["notify_service"] is service


@pytest.mark.asyncio
async def test_unload_entry_without_entities_removes_domain_service():
    """An entry whose runtime has no entities still tears down its service."""
    hass = MagicMock()
    notify_service = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {"notify_service": notify_service}}
    runtime = install_account(hass, "solo@example.com", {})
    del runtime["entities"]

    assert await notify_module.async_unload_entry(hass, runtime.config_entry)

    hass.services.async_remove.assert_called_once_with(SERVICE_NOTIFY, DOMAIN)
    assert "notify_service" not in hass.data[DATA_ALEXAMEDIA]


@pytest.mark.asyncio
async def test_unload_entry_without_accounts_or_notify_service():
    """Unloading an unknown entry removes the shared service without error."""
    hass = MagicMock()
    hass.data = {DATA_ALEXAMEDIA: {}}
    entry = MagicMock(entry_id="missing")

    assert await notify_module.async_unload_entry(hass, entry)

    hass.services.async_remove.assert_called_once_with(SERVICE_NOTIFY, DOMAIN)


# =============================================================================
# Convert
# =============================================================================


def test_convert_matches_identifiers_and_output_types():
    """Targets match entity, name, unique id, entity id and serial number."""
    player = FakeEntity()
    second = FakeEntity(
        entity_id="media_player.office",
        unique_id="uid-office",
        serial="SERIAL2",
        device_name="Office Echo",
    )
    hass = MagicMock()
    install_account(
        hass,
        EMAIL,
        {
            "entities": {
                "media_player": {
                    player.device_serial_number: player,
                    second.device_serial_number: second,
                }
            }
        },
    )
    service = AlexaNotificationService(hass)

    assert service.convert("Kitchen Echo", type_="entities") == [player]
    assert service.convert(["uid-kitchen"], type_="entities") == [player]
    assert service.convert(["media_player.kitchen"], type_="entities") == [player]
    assert service.convert(["SERIAL1"], type_="entities") == [player]
    assert service.convert(["Kitchen Echo"], type_="names") == ["Kitchen Echo"]
    assert service.convert(["uid-kitchen"], type_="serialnumbers") == ["SERIAL1"]
    assert service.convert(["SERIAL1"], type_="entity_ids") == ["media_player.kitchen"]
    assert service.convert(["unknown"]) == ["unknown"]
    assert service.convert(["unknown"], filter_matches=True) == []


# =============================================================================
# Targets
# =============================================================================


def test_targets_skips_missing_entities_and_handles_bad_timestamps():
    """Bad timestamps count as zero; only the newest last-called value wins."""
    hass = MagicMock()
    service = AlexaNotificationService(hass)

    skipped = install_account(hass, "skip@example.com", {})
    del skipped["entities"]

    bad_entity = FakeEntity(entity_id=None, unique_id="u0", attrs={"last_called": True})
    first = FakeEntity(
        entity_id="media_player.kitchen",
        unique_id="uid1",
        attrs={"last_called": True, "last_called_timestamp": "not-a-number"},
    )
    second = FakeEntity(
        entity_id="media_player.office",
        unique_id="uid2",
        attrs={"last_called": True, "last_called_timestamp": "10"},
    )
    third = FakeEntity(
        entity_id="media_player.bedroom",
        unique_id="uid3",
        attrs={"last_called": True, "last_called_timestamp": "5"},
    )
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
            "entities": {
                "media_player": {
                    "s0": None,
                    "s1": bad_entity,
                    "s2": first,
                    "s3": second,
                    "s4": third,
                }
            },
        },
    )

    assert service.targets == {
        "kitchen": "uid1",
        "office": "uid2",
        "bedroom": "uid3",
        "last_called": "uid2",
    }

    service.last_called = False
    assert "last_called" not in service.targets


def test_targets_best_timestamp_with_invalid_best_value():
    """A valid later timestamp replaces a first entity with a broken one."""
    hass = MagicMock()
    service = AlexaNotificationService(hass)
    first = FakeEntity(
        entity_id="media_player.kitchen",
        unique_id="uid1",
        attrs={"last_called": True, "last_called_timestamp": None},
    )
    second = FakeEntity(
        entity_id="media_player.office",
        unique_id="uid2",
        attrs={"last_called": True, "last_called_timestamp": 5},
    )
    install_account(
        hass,
        EMAIL,
        {
            "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
            "entities": {"media_player": {"s1": first, "s2": second}},
        },
    )

    targets = service.targets
    assert targets["last_called"] == "uid2"


# =============================================================================
# Announcement memory
# =============================================================================


def test_remember_announcement_updates_targets_and_group_members():
    """Only available devices targeted or in a targeted group are updated."""
    target = FakeEntity(serial="S1", cluster_members=["S2", "S3"])
    member = FakeEntity(serial="S2")
    unavailable = FakeEntity(
        entity_id="media_player.off", unique_id="uid-off", serial="S3", available=False
    )
    unrelated = FakeEntity(
        entity_id="media_player.other", unique_id="uid-other", serial="S4"
    )
    media_players = {
        "S1": target,
        "S2": member,
        "S3": unavailable,
        "S4": unrelated,
    }

    AlexaNotificationService._remember_announcement(
        media_players, ["S1", "GHOST"], "Dinner", "Title", "all"
    )

    target.async_set_last_message.assert_called_once_with(
        "Dinner", "announce", title="Title", method="all"
    )
    member.async_set_last_message.assert_called_once_with(
        "Dinner", "announce", title="Title", method="all"
    )
    unavailable.async_set_last_message.assert_not_called()
    unrelated.async_set_last_message.assert_not_called()


# =============================================================================
# Target normalization
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    ['["Kitchen", "Office"]', "Kitchen, Office"],
)
async def test_send_message_parses_string_targets(target):
    """A top-level string target can be JSON or comma-delimited."""
    service, _hass = make_service_with_player()
    service.convert = MagicMock(return_value=[])

    await service.async_send_message("hello", target=target)

    service.convert.assert_called_once()
    assert service.convert.call_args.args[0] == ["Kitchen", "Office"]
    assert service.convert.call_args.kwargs["type_"] == "entities"


@pytest.mark.asyncio
async def test_send_message_defaults_missing_target_and_none_data():
    """Missing targets become an empty list and None data is treated as {}."""
    service, _hass = make_service_with_player()
    service.convert = MagicMock(return_value=[])

    await service.async_send_message("hello", target=None, data=None)

    service.convert.assert_called_once()
    assert service.convert.call_args.args[0] == []
    assert service.convert.call_args.kwargs["type_"] == "entities"


# =============================================================================
# Message dispatch
# =============================================================================


@pytest.mark.asyncio
async def test_send_message_tts_uses_queue_delay_and_remembers_message():
    """The default tts type sends TTS and remembers the last message."""
    player = FakeEntity()
    service, _hass = make_service_with_player(player, options={CONF_QUEUE_DELAY: 0.25})

    await service.async_send_message("Dinner", target=["media_player.kitchen"])

    player.async_send_tts.assert_awaited_once_with("Dinner", queue_delay=0.25)
    player.async_set_last_message.assert_called_once_with("Dinner", "tts")


@pytest.mark.asyncio
async def test_send_message_tts_skips_unavailable_target():
    """Unavailable media players are not sent TTS."""
    player = FakeEntity(available=False)
    service, _hass = make_service_with_player(player)

    await service.async_send_message("Dinner", target=["media_player.kitchen"])

    player.async_send_tts.assert_not_called()
    player.async_set_last_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_data", "expected_method"),
    [({}, "all"), ({"method": "sequential"}, "sequential")],
)
async def test_send_message_announce_uses_method_and_remembers(
    extra_data, expected_method
):
    """Announce uses the default or explicit method and updates targets."""
    player = FakeEntity()
    service, _hass = make_service_with_player(player, options={CONF_QUEUE_DELAY: 0.5})

    await service.async_send_message(
        "Hello",
        target=["media_player.kitchen"],
        title="Alert",
        data={"type": "announce", **extra_data},
    )

    player.async_send_announcement.assert_awaited_once_with(
        "Hello",
        targets=[SERIAL],
        title="Alert",
        method=expected_method,
        queue_delay=0.5,
    )
    player.async_set_last_message.assert_called_once_with(
        "Hello", "announce", title="Alert", method=expected_method
    )


@pytest.mark.asyncio
async def test_send_message_push_uses_title_and_queue_delay():
    """The push type sends a mobile push notification."""
    player = FakeEntity()
    service, _hass = make_service_with_player(player, options={CONF_QUEUE_DELAY: 0.1})

    await service.async_send_message(
        "Hi",
        target=["media_player.kitchen"],
        title="Push Title",
        data={"type": "push"},
    )

    player.async_send_mobilepush.assert_awaited_once_with(
        "Hi", title="Push Title", queue_delay=0.1
    )


@pytest.mark.asyncio
async def test_send_message_dropin_notification_type():
    """The dropin_notification type sends through the mobile push endpoint."""
    player = FakeEntity()
    service, _hass = make_service_with_player(player)

    await service.async_send_message(
        "Hi",
        target=["media_player.kitchen"],
        title="Dropin Title",
        data={"type": "dropin_notification"},
    )

    player.async_send_dropin_notification.assert_awaited_once_with(
        "Hi", title="Dropin Title", queue_delay=DEFAULT_QUEUE_DELAY
    )


@pytest.mark.asyncio
async def test_send_message_rejects_unknown_data_type():
    """An unsupported notify data type raises a validation error."""
    player = FakeEntity()
    service, _hass = make_service_with_player(player)

    with pytest.raises(vol.Invalid, match="not implemented") as exc_info:
        await service.async_send_message(
            "Hi",
            target=["media_player.kitchen"],
            data={"type": "email"},
        )

    assert NOTIFY_URL in str(exc_info.value)
    player.async_send_tts.assert_not_called()
