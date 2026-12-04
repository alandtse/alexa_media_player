"""Tests for the repeat_last_message service."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_capture_events,
)

from custom_components.alexa_media.const import (
    CONF_QUEUE_DELAY,
    DATA_ALEXAMEDIA,
    DOMAIN,
    SERVICE_GET_HISTORY_RECORDS,
    SERVICE_REPEAT_LAST_MESSAGE,
)
from custom_components.alexa_media.media_player import AlexaClient
from custom_components.alexa_media.notify import AlexaNotificationService
from custom_components.alexa_media.services import AlexaMediaServices

EMAIL = "test@example.com"


def _device(serial, name, online=True):
    """Return the device data AlexaClient reads."""
    return {
        "accountName": name,
        "deviceFamily": "ECHO",
        "deviceType": "A3S5BH2HU6VAYF",
        "serialNumber": serial,
        "appDeviceList": [],
        "deviceOwnerCustomerId": "CUSTOMER1",
        "softwareVersion": "1",
        "online": online,
        "capabilities": [],
        "clusterMembers": [],
        "parentClusters": [],
        "auth_info": {
            "authenticated": True,
            "canAccessPrimeMusicContent": False,
            "customerEmail": EMAIL,
            "customerId": "CUSTOMER1",
            "customerName": "Test",
        },
    }


class TestRepeatLastMessage:
    """Test remembering and repeating the last notify message."""

    async def _setup(self, hass, *names):
        """Add a media player for each name and register the services."""
        login = MagicMock(email=EMAIL, url="amazon.com")
        login.session.closed = False
        config_entry = MockConfigEntry(
            domain=DOMAIN, data={"email": EMAIL}, state=ConfigEntryState.LOADED
        )
        config_entry.add_to_hass(hass)
        account = {
            "login_obj": login,
            "config_entry": config_entry,
            "options": {CONF_QUEUE_DELAY: 1.5},
            "entities": {"media_player": {}},
            "devices": {"media_player": {}},
        }
        hass.data[DATA_ALEXAMEDIA] = {"accounts": {EMAIL: account}}
        platform = MockEntityPlatform(hass, domain="media_player", platform_name=DOMAIN)
        # Device names now supply the entity name. A config entry is required
        # for the platform to register those devices and generate named IDs.
        platform.config_entry = config_entry
        clients = []
        for index, name in enumerate(names):
            serial = f"SERIAL{index}"
            device = _device(serial, name)
            account["devices"]["media_player"][serial] = device
            client = AlexaClient(device, login)
            client.alexa_api = MagicMock()
            client.alexa_api.update_login.return_value = False
            client.alexa_api.send_tts = AsyncMock()
            client.alexa_api.send_announcement = AsyncMock()
            client.alexa_api.send_mobilepush = AsyncMock()
            await client.init(device)
            account["entities"]["media_player"][serial] = client
            clients.append(client)
        await platform.async_add_entities(clients)
        await AlexaMediaServices(hass, functions={}).register()
        await hass.async_block_till_done()
        return clients

    async def _notify(self, hass, message, targets, data=None):
        """Send a message through the notify service."""
        service = AlexaNotificationService(hass)
        await service.async_send_message(message, target=targets, data=data)
        await hass.async_block_till_done()

    async def _repeat(self, hass, entity_ids):
        """Call the repeat_last_message service."""
        await hass.services.async_call(
            DOMAIN,
            SERVICE_REPEAT_LAST_MESSAGE,
            {"entity_id": entity_ids},
            blocking=True,
        )
        await hass.async_block_till_done()

    async def test_tts_is_remembered_and_repeated(self, hass):
        """A TTS message is stored on its target and sent again as TTS."""
        kitchen, office = await self._setup(hass, "Kitchen", "Office")

        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])

        state = hass.states.get("media_player.kitchen")
        assert state.attributes["last_message"] == "Dinner is ready"
        assert state.attributes["last_message_type"] == "tts"
        assert "last_message" in state.state_info["unrecorded_attributes"]
        assert hass.states.get("media_player.office").attributes["last_message"] is None

        kitchen.alexa_api.send_tts.reset_mock()
        await self._repeat(hass, "media_player.kitchen")

        kitchen.alexa_api.send_tts.assert_awaited_once_with(
            "Dinner is ready", customer_id="CUSTOMER1", queue_delay=1.5
        )
        office.alexa_api.send_tts.assert_not_called()

    async def test_announcement_is_remembered_and_repeated(self, hass):
        """An announcement is stored on each target and repeated on one only."""
        kitchen, office = await self._setup(hass, "Kitchen", "Office")

        await self._notify(
            hass,
            "Washing is done",
            ["media_player.kitchen", "media_player.office"],
            {"type": "announce", "method": "speak"},
        )

        for entity_id in ("media_player.kitchen", "media_player.office"):
            state = hass.states.get(entity_id)
            assert state.attributes["last_message"] == "Washing is done"
            assert state.attributes["last_message_type"] == "announce"

        kitchen.alexa_api.send_announcement.reset_mock()
        office.alexa_api.send_announcement.reset_mock()
        await self._repeat(hass, "media_player.office")

        office.alexa_api.send_announcement.assert_awaited_once_with(
            "Washing is done",
            customer_id="CUSTOMER1",
            targets=["SERIAL1"],
            title="Home Assistant",
            method="speak",
            queue_delay=1.5,
        )
        kitchen.alexa_api.send_announcement.assert_not_called()

    async def test_group_announcement_is_remembered_on_members(self, hass):
        """An announcement to a group is stored on the group and its members."""
        group, kitchen, office = await self._setup(
            hass, "Everywhere", "Kitchen", "Office"
        )
        group._cluster_members = ["SERIAL1"]

        await self._notify(
            hass,
            "Washing is done",
            ["media_player.everywhere"],
            {"type": "announce", "method": "speak"},
        )

        for entity_id in ("media_player.everywhere", "media_player.kitchen"):
            state = hass.states.get(entity_id)
            assert state.attributes["last_message"] == "Washing is done"
            assert state.attributes["last_message_type"] == "announce"
        assert hass.states.get("media_player.office").attributes["last_message"] is None

        group.alexa_api.send_announcement.reset_mock()
        await self._repeat(hass, "media_player.kitchen")

        kitchen.alexa_api.send_announcement.assert_awaited_once_with(
            "Washing is done",
            customer_id="CUSTOMER1",
            targets=["SERIAL1"],
            title="Home Assistant",
            method="speak",
            queue_delay=1.5,
        )
        group.alexa_api.send_announcement.assert_not_called()
        office.alexa_api.send_announcement.assert_not_called()

    async def test_nothing_to_repeat(self, hass):
        """The service fails when no message has been stored."""
        (kitchen,) = await self._setup(hass, "Kitchen")

        with pytest.raises(ServiceValidationError, match="No message to repeat"):
            await self._repeat(hass, "media_player.kitchen")

        kitchen.alexa_api.send_tts.assert_not_called()
        kitchen.alexa_api.send_announcement.assert_not_called()

    async def test_push_is_not_remembered(self, hass):
        """A push notification doesn't replace the last spoken message."""
        await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])

        await self._notify(
            hass, "Check your phone", ["media_player.kitchen"], {"type": "push"}
        )

        state = hass.states.get("media_player.kitchen")
        assert state.attributes["last_message"] == "Dinner is ready"

    async def test_unavailable_echo_does_not_repeat(self, hass):
        """The message is kept while the Echo is offline but not sent."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        kitchen.alexa_api.send_tts.reset_mock()

        await kitchen.refresh(
            _device("SERIAL0", "Kitchen", online=False), skip_api=True
        )
        with pytest.raises(ServiceValidationError, match="is unavailable"):
            await self._repeat(hass, "media_player.kitchen")
        kitchen.alexa_api.send_tts.assert_not_called()

        await kitchen.refresh(_device("SERIAL0", "Kitchen"), skip_api=True)
        await self._repeat(hass, "media_player.kitchen")
        kitchen.alexa_api.send_tts.assert_awaited_once()

    async def test_missing_account_does_not_repeat(self, hass):
        """The service fails cleanly if the Echo's account has gone."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        kitchen.alexa_api.send_tts.reset_mock()
        accounts = hass.data[DATA_ALEXAMEDIA]["accounts"]
        accounts["new@example.com"] = accounts.pop(EMAIL)

        with pytest.raises(ServiceValidationError, match="No account found"):
            await self._repeat(hass, "media_player.kitchen")
        kitchen.alexa_api.send_tts.assert_not_called()

    async def test_service_repeats_each_entity(self, hass):
        """Each Echo in the list repeats its own message, then unknown ones fail."""
        kitchen, office = await self._setup(hass, "Kitchen", "Office")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        await self._notify(hass, "Meeting in 5", ["media_player.office"])
        kitchen.alexa_api.send_tts.reset_mock()
        office.alexa_api.send_tts.reset_mock()

        with pytest.raises(ServiceValidationError, match=r"media_player\.unknown"):
            await self._repeat(
                hass,
                ["media_player.kitchen", "media_player.unknown", "media_player.office"],
            )

        assert kitchen.alexa_api.send_tts.await_args.args == ("Dinner is ready",)
        assert office.alexa_api.send_tts.await_args.args == ("Meeting in 5",)

    async def test_service_continues_after_unexpected_entity_error(self, hass):
        """A failing Echo does not stop the rest, and the error is aggregated."""
        kitchen, office = await self._setup(hass, "Kitchen", "Office")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        await self._notify(hass, "Meeting in 5", ["media_player.office"])
        kitchen.async_repeat_last_message = AsyncMock(
            side_effect=HomeAssistantError("boom")
        )
        office.alexa_api.send_tts.reset_mock()

        with pytest.raises(HomeAssistantError, match=r"media_player\.kitchen: boom"):
            await self._repeat(hass, ["media_player.kitchen", "media_player.office"])

        assert office.alexa_api.send_tts.await_args.args == ("Meeting in 5",)

    @pytest.mark.parametrize(
        "error",
        [
            AlexapyConnectionError,
            AlexapyLoginError,
            AlexapyTooManyRequestsError,
            TimeoutError,
        ],
    )
    @pytest.mark.parametrize("data", [None, {"type": "announce"}])
    async def test_failed_request_fails_the_call(self, hass, data, error):
        """A failed request is reported and the message can be repeated later."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"], data)
        api = kitchen.alexa_api
        send = api.send_announcement if data else api.send_tts
        send.side_effect = error

        with pytest.raises(
            HomeAssistantError, match=rf"media_player\.kitchen: {error.__name__}"
        ):
            await self._repeat(hass, "media_player.kitchen")

        send.side_effect = None
        send.reset_mock()
        await self._repeat(hass, "media_player.kitchen")
        send.assert_awaited_once()

    async def test_unexpected_error_is_not_swallowed(self, hass):
        """An unknown exception still reaches the caller."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        kitchen.alexa_api.send_tts.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await self._repeat(hass, "media_player.kitchen")

    async def test_login_error_requests_relogin(self, hass):
        """A login error asks the integration to log in again."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        kitchen.alexa_api.send_tts.side_effect = AlexapyLoginError
        events = async_capture_events(hass, "alexa_media_relogin_required")

        with pytest.raises(HomeAssistantError):
            await self._repeat(hass, "media_player.kitchen")
        await hass.async_block_till_done()

        assert len(events) == 1

    async def test_stale_login_error_does_not_request_relogin(self, hass):
        """A login error from a replaced login leaves the new login alone."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        account = hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]
        events = async_capture_events(hass, "alexa_media_relogin_required")

        async def send(*args, **kwargs):
            # The login is replaced while the request is still in flight
            account["login_obj"] = MagicMock(email=EMAIL, url="amazon.com")
            raise AlexapyLoginError

        kitchen.alexa_api.send_tts.side_effect = send

        with pytest.raises(HomeAssistantError):
            await self._repeat(hass, "media_player.kitchen")
        await hass.async_block_till_done()

        assert not events

    async def test_repeat_uses_replaced_login(self, hass):
        """A login replaced since the last send is picked up before repeating."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        login = MagicMock(email=EMAIL, url="amazon.com")
        hass.data[DATA_ALEXAMEDIA]["accounts"][EMAIL]["login_obj"] = login

        await self._repeat(hass, "media_player.kitchen")

        kitchen.alexa_api.update_login.assert_called_with(login)

    async def test_requests_are_sent_together(self, hass):
        """Requests overlap so alexapy can queue them into one sequence."""
        players = await self._setup(hass, "Kitchen", "Office")
        entity_ids = ["media_player.kitchen", "media_player.office"]
        await self._notify(hass, "Dinner is ready", entity_ids)
        started = []
        all_started = asyncio.Event()

        async def send(*args, **kwargs):
            started.append(args)
            if len(started) == len(players):
                all_started.set()
            await all_started.wait()

        for player in players:
            player.alexa_api.send_tts.side_effect = send

        async with asyncio.timeout(1):
            await self._repeat(hass, entity_ids)

    async def test_cancelled_call_still_reports_login_error(self, hass):
        """A login error after cancelling the call still asks for a relogin."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        started, release = asyncio.Event(), asyncio.Event()
        events = async_capture_events(hass, "alexa_media_relogin_required")

        async def send(*args, **kwargs):
            started.set()
            await release.wait()
            raise AlexapyLoginError

        kitchen.alexa_api.send_tts.side_effect = send
        call = asyncio.create_task(self._repeat(hass, "media_player.kitchen"))
        async with asyncio.timeout(1):
            await started.wait()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            release.set()
            await hass.async_block_till_done()

        assert len(events) == 1

    async def test_cancelled_call_still_sends(self, hass):
        """Cancelling the call doesn't leave the message in alexapy's queue."""
        (kitchen,) = await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        started, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await release.wait()
            sent.set()

        kitchen.alexa_api.send_tts.side_effect = send
        call = asyncio.create_task(self._repeat(hass, "media_player.kitchen"))
        async with asyncio.timeout(1):
            await started.wait()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            # Home Assistant still tracks the send, so shutdown waits for it
            pending = asyncio.create_task(hass.async_block_till_done())
            done, _ = await asyncio.wait([pending], timeout=0.05)
            assert not done
            release.set()
            await pending
        assert sent.is_set()

    async def test_history_update_keeps_message_unrecorded(self, hass):
        """Fetching history records keeps the message out of the recorder."""
        await self._setup(hass, "Kitchen")
        await self._notify(hass, "Dinner is ready", ["media_player.kitchen"])
        record = {
            "deviceSerialNumber": "SERIAL0",
            "creationTimestamp": 1,
            "description": {"summary": "what time is it"},
        }

        with patch(
            "custom_components.alexa_media.services.AlexaAPI", autospec=True
        ) as amazon:
            amazon.get_customer_history_records.return_value = [record]
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_HISTORY_RECORDS,
                {"entity_id": "media_player.kitchen"},
                blocking=True,
            )

        state = hass.states.get("media_player.kitchen")
        assert state.attributes["history_records"][0]["summary"] == "what time is it"
        assert "last_message" in state.state_info["unrecorded_attributes"]


@pytest.mark.parametrize("allowed", [True, False, None])
async def test_repeat_checks_all_permissions_before_replay(hass, allowed):
    """Authorize every target before replay, rejecting missing users too."""
    entity_ids = ["media_player.kitchen", "media_player.office"]
    players = {entity_id: MagicMock(entity_id=entity_id) for entity_id in entity_ids}
    for player in players.values():
        player.async_repeat_last_message = AsyncMock()
    hass.data[DATA_ALEXAMEDIA] = {
        "accounts": {
            EMAIL: {
                "login_obj": MagicMock(),
                "config_entry": MagicMock(state=ConfigEntryState.LOADED),
                "entities": {"media_player": players},
            }
        }
    }
    user = MagicMock()
    user.permissions.check_entity.side_effect = [True, allowed]
    call = MagicMock(data={"entity_id": entity_ids}, context=Context(user_id="caller"))
    services = AlexaMediaServices(hass, functions={})
    with patch.object(
        hass.auth,
        "async_get_user",
        AsyncMock(return_value=user if allowed is not None else None),
    ) as get_user:
        if allowed:
            await services.repeat_last_message(call)
        else:
            with pytest.raises(UnknownUser if allowed is None else Unauthorized):
                await services.repeat_last_message(call)
        get_user.assert_awaited_once_with("caller")
    if allowed is not None:
        assert user.permissions.check_entity.call_args_list == [
            ((entity_id, POLICY_CONTROL),) for entity_id in entity_ids
        ]
    for player in players.values():
        if allowed:
            player.async_repeat_last_message.assert_awaited_once_with()
        else:
            player.async_repeat_last_message.assert_not_awaited()
