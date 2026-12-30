"""Alexa shopping, to-do and custom lists as to-do list entities."""

import asyncio
from copy import deepcopy
from datetime import timedelta
import json
import logging
from pathlib import Path
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyError,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.todo import DOMAIN as TODO_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_EMAIL,
    CONF_URL,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from runtime_test_helpers import attach_account, install_account, make_runtime

import custom_components.alexa_media as alexa_media
from custom_components.alexa_media import (
    _register_account_device,
    account_device_identifier,
)
from custom_components.alexa_media.const import DATA_ALEXAMEDIA, DOMAIN
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.runtime_data import AlexaRuntimeData
import custom_components.alexa_media.sensor as alexa_sensor
from custom_components.alexa_media.todo import (
    ACCOUNT_KEY,
    ATTR_LAST_READ_ITEMS,
    ATTR_OLDER_COMPLETED_UNREAD,
    LISTS_DISCOVERY_RETRY_DELAYS,
    LISTS_REFRESH_COOLDOWN,
    LISTS_SCAN_INTERVAL,
    LISTS_SCAN_INTERVAL_DISABLED,
    LISTS_SCAN_INTERVAL_WITHOUT_PUSH,
    AlexaListReadSensor,
    AlexaListsCoordinator,
    _access_token_usable,
)

EMAIL = "test@example.com"

LISTS = [
    {"listId": "shop-1", "listType": "SHOP", "version": 3},
    {"listId": "todo-1", "listType": "TODO", "version": 1},
    {
        "listId": "custom-1",
        "listType": "CUSTOM",
        "listName": "Hardware store",
        "version": 2,
    },
    {
        "listId": "old-1",
        "listType": "CUSTOM",
        "listName": "Old",
        "listStatus": "ARCHIVED",
        "version": 9,
    },
]
ITEMS = {
    "shop-1": [
        {"itemId": "milk", "itemName": "milk", "itemStatus": "ACTIVE", "version": 7},
        {"itemId": "eggs", "itemName": "eggs", "itemStatus": "COMPLETE", "version": 2},
    ],
    "todo-1": [],
    "custom-1": [
        {"itemId": "screws", "itemName": "screws", "itemStatus": "ACTIVE", "version": 1}
    ],
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


@pytest.fixture
def api():
    """Patch the Alexa list API of AlexaPy."""
    items = deepcopy(ITEMS)
    mock = MagicMock()
    mock.items = items
    mock.get_lists = AsyncMock(side_effect=lambda login, **kwargs: deepcopy(LISTS))
    # The test's source of items; get_list_items_page serves them as one page.
    mock.read_items = AsyncMock(
        side_effect=lambda login, list_id, **kwargs: deepcopy(items[list_id])
    )

    async def _page(login, list_id, *, limit=100, next_token=None):
        records = await mock.read_items(login, list_id)
        return None if records is None else {"itemInfoList": records}

    mock.get_list_items_page = AsyncMock(side_effect=_page)
    mock.add_list_item = AsyncMock(
        return_value={"itemInfoList": [{"itemId": "new"}], "failures": []}
    )
    mock.update_list_item = AsyncMock(return_value={"itemInfo": {"itemId": "milk"}})
    mock.delete_list_item = AsyncMock(return_value=True)
    with patch("custom_components.alexa_media.todo.AlexaAPI", mock):
        yield mock


@pytest.fixture
def account():
    """Return the runtime record that the integration keeps for one login."""
    return make_runtime(
        {
            "login_obj": MagicMock(
                email=EMAIL,
                url="amazon.com",
                status={"login_successful": True},
                # A login whose token cannot be renewed; see the test below.
                test_loggedin=AsyncMock(return_value=False),
            )
        }
    )


@pytest.fixture
async def entry(hass, account):
    """Set up only the to-do platform of an Alexa account.

    With the read_sensors fixture, a stand-in sensor platform is set up first,
    as the account setup does, so the lists get their read sensors.
    """
    hass.config.components.update({"http", "persistent_notification"})
    platforms: list[str] = []

    async def _setup_entry(hass, config_entry):
        attach_account(config_entry, account)
        _register_account_device(hass, config_entry)
        platforms[:] = ["sensor", "todo"] if account.get(WITH_SENSORS) else ["todo"]
        # One after the other, as the account setup forwards them.
        for platform in platforms:
            await hass.config_entries.async_forward_entry_setups(
                config_entry, [platform]
            )
        return True

    async def _unload_entry(hass, config_entry):
        return await hass.config_entries.async_unload_platforms(config_entry, platforms)

    config_entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_EMAIL: EMAIL, CONF_URL: "amazon.com"}
    )
    config_entry.add_to_hass(hass)
    with (
        patch.object(alexa_media, "async_setup", AsyncMock(return_value=True)),
        patch.object(alexa_media, "async_setup_entry", _setup_entry),
        patch.object(alexa_media, "async_unload_entry", _unload_entry),
    ):
        yield config_entry
        if config_entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(config_entry.entry_id)
            await hass.async_block_till_done()


WITH_SENSORS = "_test_with_sensors"
LAST_READ_CLOCK_START = "2026-01-05 08:00:00+00:00"
SERVICE_READ_INTERVAL = timedelta(minutes=1)


@pytest.fixture
def read_sensors(account, monkeypatch):
    """Set up a stand-in sensor platform and enable the list read sensors.

    The real sensor platform needs a whole account; the lists only use the
    add callback it keeps on the account.
    """

    async def _setup_sensors(hass, config_entry, async_add_entities):
        account["sensor_add_devices"] = async_add_entities
        return True

    monkeypatch.setattr(alexa_sensor, "async_setup_entry", _setup_sensors)
    monkeypatch.setattr(
        AlexaListReadSensor, "_attr_entity_registry_enabled_default", True
    )
    account[WITH_SENSORS] = True


def _sensor_id(hass, config_entry, list_id):
    return er.async_get(hass).async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, f"{config_entry.entry_id}_list_{list_id}_last_read"
    )


def _read_at(hass, entity_id):
    return dt_util.parse_datetime(hass.states.get(entity_id).state)


async def _load(hass, config_entry):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass, config_entry, list_id):
    return er.async_get(hass).async_get_entity_id(
        TODO_DOMAIN, DOMAIN, f"{config_entry.entry_id}_list_{list_id}"
    )


async def _items(hass, entity_id):
    response = await hass.services.async_call(
        TODO_DOMAIN,
        "get_items",
        {},
        target={"entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    return response[entity_id]["items"]


async def test_lists_become_entities_on_the_account_device(hass, api, entry):
    """Each active list is one entity; archived lists are skipped."""
    await _load(hass, entry)

    registry = er.async_get(hass)
    shop = _entity_id(hass, entry, "shop-1")
    todo = _entity_id(hass, entry, "todo-1")
    custom = _entity_id(hass, entry, "custom-1")
    assert _entity_id(hass, entry, "old-1") is None
    # Until Lokalise adds the names to the translation files, the entities
    # use the English names of strings.json.
    assert shop.endswith("_shopping_list")
    assert todo.endswith("_to_do_list")
    assert custom.endswith("_hardware_store")

    strings = json.loads(
        (Path(alexa_media.__file__).parent / "strings.json").read_text()
    )["entity"]["todo"]
    assert registry.async_get(shop).translation_key == "shopping_list"
    assert registry.async_get(todo).translation_key == "to_do_list"
    assert registry.async_get(custom).translation_key is None
    assert (
        hass.states.get(shop)
        .attributes["friendly_name"]
        .endswith(strings["shopping_list"]["name"])
    )
    assert (
        hass.states.get(todo)
        .attributes["friendly_name"]
        .endswith(strings["to_do_list"]["name"])
    )
    assert (
        hass.states.get(custom).attributes["friendly_name"].endswith("Hardware store")
    )

    device = registry.async_get(shop).device_id
    assert device is not None
    from homeassistant.helpers import device_registry as dr

    assert dr.async_get(hass).async_get(device).identifiers == {
        account_device_identifier(entry)
    }

    # The state counts the items that still need action.
    assert hass.states.get(shop).state == "1"
    assert hass.states.get(todo).state == "0"
    assert await _items(hass, shop) == [
        {"uid": "milk", "summary": "milk", "status": "needs_action"},
        {"uid": "eggs", "summary": "eggs", "status": "completed"},
    ]


async def test_local_reordering_survives_refresh_and_reload(hass, api, entry, account):
    """Reordering is persisted locally and does not send requests to Alexa."""
    api.items["shop-1"] = [
        {"itemId": uid, "itemName": uid, "itemStatus": "ACTIVE", "version": 1}
        for uid in ("a", "b", "c")
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    api.get_list_items_page.reset_mock()
    await entity.async_move_todo_item("c", None)
    assert [item["uid"] for item in await _items(hass, shop)] == ["c", "a", "b"]
    api.get_list_items_page.assert_not_awaited()
    api.update_list_item.assert_not_awaited()
    api.add_list_item.assert_not_awaited()
    api.delete_list_item.assert_not_awaited()

    api.items["shop-1"].insert(
        0, {"itemId": "d", "itemName": "d", "itemStatus": "ACTIVE", "version": 1}
    )
    await account[ACCOUNT_KEY].async_refresh()
    assert [item["uid"] for item in await _items(hass, shop)] == ["c", "a", "b", "d"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert [item["uid"] for item in await _items(hass, shop)] == ["c", "a", "b", "d"]


async def test_unordered_list_keeps_alexa_order(hass, api, entry):
    """A list without a local order keeps Alexa's exact item order."""
    api.items["shop-1"] = [
        {"itemId": "done", "itemName": "done", "itemStatus": "COMPLETE", "version": 1},
        {"itemId": "open", "itemName": "open", "itemStatus": "ACTIVE", "version": 1},
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    assert [item["uid"] for item in await _items(hass, shop)] == ["done", "open"]


async def test_order_completion_reopening_and_failed_refresh(hass, api, entry, account):
    """Only confirmed reads reconcile completed and reopened items."""
    api.items["shop-1"] = [
        {"itemId": uid, "itemName": uid, "itemStatus": "ACTIVE", "version": 1}
        for uid in ("a", "b", "c")
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    await entity.async_move_todo_item("c", None)
    api.items["shop-1"][2]["itemStatus"] = "COMPLETE"
    await account[ACCOUNT_KEY].async_refresh()
    assert [item["uid"] for item in await _items(hass, shop)] == ["a", "b", "c"]
    api.items["shop-1"][2]["itemStatus"] = "ACTIVE"
    api.read_items.side_effect = AlexapyConnectionError("offline")
    await account[ACCOUNT_KEY].async_refresh()
    assert hass.states.get(shop).state != STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await entity.async_move_todo_item("a", "b")
    api.read_items.side_effect = lambda login, list_id, **kwargs: deepcopy(
        api.items[list_id]
    )
    await account[ACCOUNT_KEY].async_refresh()
    assert [item["uid"] for item in await _items(hass, shop)] == ["a", "b", "c"]


async def test_order_load_failure_does_not_block_lists(hass, api, entry, caplog):
    """A storage read failure leaves the list available without local ordering."""
    api.items["shop-1"].append(
        {"itemId": "bread", "itemName": "bread", "itemStatus": "ACTIVE", "version": 1}
    )
    with patch(
        "custom_components.alexa_media.todo_order.Store.async_load",
        new_callable=AsyncMock,
        side_effect=OSError("disk"),
    ):
        await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    assert hass.states.get(shop).state != STATE_UNAVAILABLE
    assert [item["uid"] for item in await _items(hass, shop)] == [
        "milk",
        "eggs",
        "bread",
    ]
    with pytest.raises(HomeAssistantError, match="could not be loaded"):
        await entity.async_move_todo_item("bread", None)
    assert "Unable to load the local Alexa list order" in caplog.text


@pytest.mark.parametrize("single_list", [False, True])
async def test_order_reconcile_save_failure_and_recovery(
    hass, api, entry, account, caplog, single_list
):
    """A failed order save does not prevent item updates or later reconciliation."""
    api.items["shop-1"] = [
        {"itemId": uid, "itemName": uid, "itemStatus": "ACTIVE", "version": 1}
        for uid in ("a", "b", "c")
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    coordinator = account[ACCOUNT_KEY]
    await entity.async_move_todo_item("c", None)
    api.items["shop-1"].append(
        {"itemId": "d", "itemName": "d", "itemStatus": "ACTIVE", "version": 1}
    )
    with patch.object(
        coordinator.order._store, "async_save", AsyncMock(side_effect=OSError("disk"))
    ):
        if single_list:
            await coordinator.async_refresh_list("shop-1")
        else:
            await coordinator.async_refresh()
    assert hass.states.get(shop).state != STATE_UNAVAILABLE
    assert [item["uid"] for item in await _items(hass, shop)] == ["c", "a", "b", "d"]
    assert "Unable to save the local Alexa list order" in caplog.text
    await coordinator.async_refresh()
    api.items["shop-1"].insert(
        0, {"itemId": "e", "itemName": "e", "itemStatus": "ACTIVE", "version": 1}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert [item["uid"] for item in await _items(hass, shop)] == [
        "c",
        "a",
        "b",
        "d",
        "e",
    ]


async def test_order_with_completed_items(hass, api, entry):
    """Only active items can be moved; completed items keep their relative order."""
    api.items["shop-1"] = [
        {"itemId": uid, "itemName": uid, "itemStatus": status, "version": 1}
        for uid, status in (
            ("done1", "COMPLETE"),
            ("a", "ACTIVE"),
            ("done2", "COMPLETE"),
            ("b", "ACTIVE"),
        )
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    await entity.async_move_todo_item("b", None)
    assert [item["uid"] for item in await _items(hass, shop)] == [
        "b",
        "a",
        "done1",
        "done2",
    ]
    with pytest.raises(HomeAssistantError, match="not an active"):
        await entity.async_move_todo_item("done1", None)
    with pytest.raises(HomeAssistantError, match="preceding item"):
        await entity.async_move_todo_item("a", "done1")


@pytest.fixture
async def todo_ws_client(hass, hass_ws_client):
    """Set up HTTP for the websocket client."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "http", {})
    return await hass_ws_client()


async def test_websocket_move_notifies_subscribers(hass, api, todo_ws_client, entry):
    """Home Assistant's move command updates the subscribed list immediately."""
    api.items["shop-1"] = [
        {"itemId": uid, "itemName": uid, "itemStatus": "ACTIVE", "version": 1}
        for uid in ("a", "b")
    ]
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    client = todo_ws_client
    await client.send_json({"id": 1, "type": "todo/item/subscribe", "entity_id": shop})
    assert (await client.receive_json())["success"]
    assert [
        item["uid"] for item in (await client.receive_json())["event"]["items"]
    ] == ["a", "b"]
    await client.send_json(
        {"id": 2, "type": "todo/item/move", "entity_id": shop, "uid": "b"}
    )
    messages = [await client.receive_json(), await client.receive_json()]
    assert any(msg.get("id") == 2 and msg.get("success") for msg in messages)
    event = next(msg["event"] for msg in messages if msg.get("type") == "event")
    assert [item["uid"] for item in event["items"]] == ["b", "a"]


async def test_add_rename_check_off_and_delete(hass, api, entry, account):
    """Writes pass the item version and read the list again."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]

    await hass.services.async_call(
        TODO_DOMAIN,
        "add_item",
        {"item": "bread"},
        target={"entity_id": shop},
        blocking=True,
    )
    api.add_list_item.assert_awaited_once_with(login, "shop-1", "bread")

    api.get_list_items_page.reset_mock()
    await hass.services.async_call(
        TODO_DOMAIN,
        "update_item",
        {"item": "milk", "rename": "oat milk", "status": "completed"},
        target={"entity_id": shop},
        blocking=True,
    )
    # A rename and a status change go out as one request.
    api.update_list_item.assert_awaited_once_with(
        login, "shop-1", "milk", 7, name="oat milk", completed=True
    )
    api.get_list_items_page.assert_awaited_once_with(
        login, "shop-1", limit=100, next_token=None
    )

    await hass.services.async_call(
        TODO_DOMAIN,
        "remove_item",
        {"item": ["eggs"]},
        target={"entity_id": shop},
        blocking=True,
    )
    api.delete_list_item.assert_awaited_once_with(login, "shop-1", "eggs", 2)


async def test_update_without_a_change_sends_nothing(hass, api, entry):
    """Setting an item to what it already is makes no request."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")

    await hass.services.async_call(
        TODO_DOMAIN,
        "update_item",
        {"item": "milk", "status": "needs_action"},
        target={"entity_id": shop},
        blocking=True,
    )
    api.update_list_item.assert_not_awaited()

    await hass.services.async_call(
        TODO_DOMAIN,
        "update_item",
        {"item": "eggs", "status": "needs_action"},
        target={"entity_id": shop},
        blocking=True,
    )
    api.update_list_item.assert_awaited_once()
    assert api.update_list_item.await_args.kwargs == {
        "name": None,
        "completed": False,
    }


@pytest.mark.parametrize(
    "add_result",
    [
        pytest.param(None, id="rejected"),
        pytest.param({"itemInfoList": [], "failures": [{"x": 1}]}, id="item-failed"),
        pytest.param(AlexapyConnectionError("down"), id="connection"),
        pytest.param(AlexapyTooManyRequestsError("slow down"), id="throttled"),
    ],
)
async def test_failed_add_raises_and_reads_the_list(hass, api, entry, add_result):
    """A failed write is reported, and the list is read again."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    if isinstance(add_result, Exception):
        api.add_list_item.side_effect = add_result
    else:
        api.add_list_item.return_value = add_result
    api.read_items.reset_mock()

    with pytest.raises(HomeAssistantError, match="Unable to add the item"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "add_item",
            {"item": "bread"},
            target={"entity_id": shop},
            blocking=True,
        )
    api.read_items.assert_awaited_once()
    assert hass.states.get(shop).state == "1"


async def test_failed_update_raises(hass, api, entry):
    """Alexa rejecting an update is an error."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    api.update_list_item.return_value = None

    with pytest.raises(HomeAssistantError, match="Unable to update the item"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "update_item",
            {"item": "milk", "rename": "oat milk"},
            target={"entity_id": shop},
            blocking=True,
        )


async def test_one_failed_delete_does_not_stop_the_others(hass, api, entry):
    """Every item is tried; the error names how many failed."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    api.delete_list_item.side_effect = [False, True]

    with pytest.raises(HomeAssistantError, match="Unable to delete 1 of 2 items"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "remove_item",
            {"item": ["milk", "eggs"]},
            target={"entity_id": shop},
            blocking=True,
        )
    assert api.delete_list_item.await_count == 2


async def test_transient_failures_keep_the_cached_lists(hass, api, entry, account):
    """Failed or malformed reads keep the last good items and availability."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    custom = _entity_id(hass, entry, "custom-1")

    for failure in (
        AlexapyConnectionError("down"),
        AlexapyTooManyRequestsError("slow down"),
    ):
        api.get_lists.side_effect = failure
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert hass.states.get(shop).state == "1"
        assert len(coordinator.data["shop-1"].items) == 2

    api.get_lists.side_effect = None
    api.get_lists.return_value = None  # malformed or unsuccessful response
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert hass.states.get(shop).state == "1"
    assert len(coordinator.data["shop-1"].items) == 2

    # One list failing keeps its items; another list still updates.
    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
    api.items["custom-1"].append(
        {"itemId": "nails", "itemName": "nails", "itemStatus": "ACTIVE", "version": 1}
    )
    api.read_items.side_effect = lambda login, list_id, **kwargs: (
        None if list_id == "shop-1" else deepcopy(api.items[list_id])
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert hass.states.get(shop).state == "1"
    assert hass.states.get(custom).state == "2"

    # Recovery: the next good read updates the list.
    api.items["shop-1"].pop(0)
    api.read_items.side_effect = lambda login, list_id, **kwargs: deepcopy(
        api.items[list_id]
    )
    await coordinator.async_refresh()
    assert hass.states.get(shop).state == "0"


async def _advance(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_a_failed_first_read_is_retried_a_few_times(hass, api, entry):
    """A failed first read is retried after the retry delays, then by polling."""
    api.get_lists.side_effect = AlexapyConnectionError("down")
    await _load(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert _entity_id(hass, entry, "shop-1") is None

    for delay in LISTS_DISCOVERY_RETRY_DELAYS:
        await _advance(hass, delay + 1)
    assert api.get_lists.await_count == 1 + len(LISTS_DISCOVERY_RETRY_DELAYS)
    # The retries are bounded; the next read is the regular poll.
    await _advance(hass, LISTS_DISCOVERY_RETRY_DELAYS[-1] * 2)
    assert api.get_lists.await_count == 1 + len(LISTS_DISCOVERY_RETRY_DELAYS)

    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
    await _advance(hass, LISTS_SCAN_INTERVAL.total_seconds() + 1)
    shop = _entity_id(hass, entry, "shop-1")
    assert shop is not None
    assert hass.states.get(shop).state == "1"


async def test_lists_appear_when_a_retry_succeeds(hass, api, entry):
    """The first retry that reads the lists adds them and ends the retries."""
    api.get_lists.side_effect = [AlexapyConnectionError("down"), deepcopy(LISTS)]
    await _load(hass, entry)
    assert _entity_id(hass, entry, "shop-1") is None

    await _advance(hass, LISTS_DISCOVERY_RETRY_DELAYS[0] + 1)
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"
    await _advance(hass, sum(LISTS_DISCOVERY_RETRY_DELAYS))
    assert api.get_lists.await_count == 2


async def test_a_slow_first_read_does_not_delay_the_setup(hass, api, entry):
    """The account setup finishes while the first read of the lists waits."""
    release = asyncio.Event()

    async def _slow(login, **kwargs):
        await release.wait()
        return deepcopy(LISTS)

    api.get_lists.side_effect = _slow
    await _load(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert _entity_id(hass, entry, "shop-1") is None

    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"


@pytest.mark.parametrize("first_read", ["waiting", "failed"])
async def test_unload_cancels_the_first_read_and_its_retries(
    hass, api, entry, first_read
):
    """Unloading cancels a first read that still waits, and pending retries."""
    cancelled = asyncio.Event()

    async def _hang(login, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    api.get_lists.side_effect = (
        _hang if first_read == "waiting" else AlexapyConnectionError("down")
    )
    await _load(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert cancelled.is_set() == (first_read == "waiting")

    await _advance(hass, sum(LISTS_DISCOVERY_RETRY_DELAYS) * 2)
    assert api.get_lists.await_count == 1


async def test_a_list_without_items_yet_is_unavailable(hass, api, entry):
    """A list whose items could never be read is unavailable, not empty."""
    api.read_items.side_effect = lambda login, list_id, **kwargs: (
        None if list_id == "todo-1" else deepcopy(ITEMS[list_id])
    )
    await _load(hass, entry)
    assert hass.states.get(_entity_id(hass, entry, "todo-1")).state == (
        STATE_UNAVAILABLE
    )
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"


async def test_new_and_removed_lists(hass, api, entry, account):
    """A new list is added; a list deleted in the app becomes unavailable."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    custom = _entity_id(hass, entry, "custom-1")

    lists = [record for record in LISTS if record["listId"] != "custom-1"]
    lists.append({"listId": "custom-2", "listType": "CUSTOM", "listName": "Party"})
    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(lists)
    api.items["custom-2"] = []
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(custom).state == STATE_UNAVAILABLE
    party = _entity_id(hass, entry, "custom-2")
    assert party.endswith("_party")
    assert hass.states.get(party).state == "0"


async def test_disabled_lists_are_not_read(hass, api, entry, account):
    """Disabling a list entity stops reading its items."""
    await _load(hass, entry)
    er.async_get(hass).async_update_entity(
        _entity_id(hass, entry, "custom-1"),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    api.read_items.reset_mock()

    await account[ACCOUNT_KEY].async_refresh()

    read = {call.args[1] for call in api.read_items.await_args_list}
    assert read == {"shop-1", "todo-1"}


async def test_all_lists_disabled_skips_item_reads_and_slows_polling(
    hass, api, entry, account
):
    """With every list entity disabled, get_lists still runs so new lists appear."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    registry = er.async_get(hass)
    for list_id in ("shop-1", "todo-1", "custom-1"):
        registry.async_update_entity(
            _entity_id(hass, entry, list_id),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    api.get_lists.reset_mock()
    api.read_items.reset_mock()
    api.get_list_items_page.reset_mock()

    await coordinator.async_refresh()

    api.get_lists.assert_awaited_once()
    api.read_items.assert_not_awaited()
    api.get_list_items_page.assert_not_awaited()
    assert coordinator.last_update_success
    assert coordinator.data
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_DISABLED

    # A new list created in Alexa (or via create_list) is discovered on refresh
    # and restores the normal polling interval.
    api.get_lists.side_effect = None
    api.get_lists.return_value = [
        *deepcopy(LISTS),
        {"listId": "new-1", "listType": "CUSTOM", "listName": "New", "version": 1},
    ]
    api.items["new-1"] = [
        {"itemId": "n1", "itemName": "item", "itemStatus": "ACTIVE", "version": 1}
    ]
    api.get_lists.reset_mock()
    api.get_list_items_page.reset_mock()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    api.get_lists.assert_awaited_once()
    read = [call.args[1] for call in api.get_list_items_page.await_args_list]
    assert read == ["new-1"]
    assert hass.states.get(_entity_id(hass, entry, "new-1")).state == "1"
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH


async def test_all_lists_disabled_before_first_load_skips_item_reads(
    hass, api, entry, account
):
    """Lists disabled before the first read skip item reads but still check get_lists."""
    registry = er.async_get(hass)
    for list_id in ("shop-1", "todo-1", "custom-1"):
        registered = registry.async_get_or_create(
            TODO_DOMAIN,
            DOMAIN,
            f"{entry.entry_id}_list_{list_id}",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        assert registered.disabled_by is er.RegistryEntryDisabler.USER
        assert registered.config_entry_id == entry.entry_id
    api.get_lists.reset_mock()
    api.read_items.reset_mock()
    api.get_list_items_page.reset_mock()

    await _load(hass, entry)

    api.get_lists.assert_awaited_once()
    api.read_items.assert_not_awaited()
    api.get_list_items_page.assert_not_awaited()
    assert account[ACCOUNT_KEY].update_interval == LISTS_SCAN_INTERVAL_DISABLED
    assert hass.states.get(_entity_id(hass, entry, "shop-1")) is None

    # Enabling one list and reloading reads its items and restores the interval.
    registry.async_update_entity(_entity_id(hass, entry, "shop-1"), disabled_by=None)
    api.get_lists.reset_mock()
    api.get_list_items_page.reset_mock()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    api.get_lists.assert_awaited_once()
    read = [call.args[1] for call in api.get_list_items_page.await_args_list]
    assert read == ["shop-1"]
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"
    assert account[ACCOUNT_KEY].update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH


async def test_item_read_401_while_get_lists_succeeds_reports_relogin_once(
    hass, api, entry, account
):
    """A persistent 401 on one list's items does not report a relogin on every poll."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105

    token_counter = 0

    async def _refresh():
        nonlocal token_counter
        token_counter += 1
        login.access_token = f"renewed-{token_counter}"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    fail_shop = True

    async def _page(login_obj, list_id, *, limit=100, next_token=None):
        if list_id == "shop-1" and fail_shop:
            raise AlexapyLoginError("401")
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = _page
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        # Poll 1: get_lists succeeds, shop-1 items fail 401 -> renews, retries,
        # fails 401 again -> reports relogin once.
        await coordinator.async_refresh()
        assert report.call_count == 1
        assert login.refresh_access_token.await_count == 1

        # Poll 2: get_lists still succeeds, shop-1 items still fail 401 ->
        # episode has not ended, so no second relogin or renewal.
        await coordinator.async_refresh()
        assert report.call_count == 1
        assert login.refresh_access_token.await_count == 1

        # Poll 3: shop-1 items succeed -> episode ends.
        fail_shop = False
        await coordinator.async_refresh()
        assert report.call_count == 1

        # Poll 4: a later 401 starts a new episode.
        fail_shop = True
        await coordinator.async_refresh()
        assert report.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": AlexapyConnectionError("down")},
        {"side_effect": ValueError("bad answer")},
        {"return_value": {"itemInfoList": None}},
    ],
    ids=["connection", "value", "malformed"],
)
async def test_an_item_failure_for_another_reason_ends_the_relogin_episode(
    hass, api, entry, account, failure
):
    """A list that keeps failing does not hide the next expired login."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    account["login_obj"].test_loggedin = AsyncMock(return_value=False)
    shop_page = AsyncMock(**failure)

    async def _page(login, list_id, **kwargs):
        if list_id == "shop-1":
            return await shop_page()
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = _page
    read_lists = api.get_lists.side_effect
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        assert report.call_count == 1

        # The login works again, but the items of one list still can't be read.
        api.get_lists.side_effect = read_lists
        await coordinator.async_refresh()
        shop_page.assert_awaited_once()
        assert coordinator.data["shop-1"].confirmed is False
        assert report.call_count == 1

        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        assert report.call_count == 2


def _one_list_refused(api):
    """Refuse the items of one list on login while every other read works."""

    async def _page(login, list_id, **kwargs):
        if list_id == "shop-1":
            raise AlexapyLoginError("401")
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = _page


async def test_a_token_that_runs_out_after_a_reported_relogin_is_renewed(
    hass, api, entry, account
):
    """One refused list does not stop the other lists once the token runs out."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.test_loggedin = AsyncMock(return_value=True)
    api.get_lists.side_effect = _lists_with_a_usable_token(login)
    _one_list_refused(api)
    custom = _entity_id(hass, entry, "custom-1")
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_refresh()
        assert report.call_count == 1
        assert login.refresh_access_token.await_count == 1

        # The token still works: it is not renewed for the refused list.
        login.test_loggedin.reset_mock()
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        login.test_loggedin.assert_not_awaited()
        assert login.refresh_access_token.await_count == 1

        for renewals in (2, 3):
            login.expires_in = time.time() - 60
            api.items["custom-1"].append(
                {
                    "itemId": f"new-{renewals}",
                    "itemName": "new",
                    "itemStatus": "ACTIVE",
                    "version": 1,
                }
            )
            await coordinator.async_refresh()
            assert login.refresh_access_token.await_count == renewals
            assert coordinator.last_update_success
            # One item more on each poll, as on Alexa.
            assert hass.states.get(custom).state == str(renewals)
            assert coordinator.data["shop-1"].confirmed is False
        assert report.call_count == 1


@pytest.mark.parametrize(
    ("logged_in", "renewal"),
    [(False, True), (True, False), (True, AlexapyConnectionError("down"))],
    ids=["logged-out", "refused", "error"],
)
async def test_a_failed_renewal_after_a_reported_relogin_reports_nothing(
    hass, api, entry, account, logged_in, renewal
):
    """An expired token that can't be renewed does not report a second relogin."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, renewal)
    login.test_loggedin = AsyncMock(return_value=logged_in)
    api.get_lists.side_effect = _lists_with_a_usable_token(login)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert login.test_loggedin.await_count == 2
        assert coordinator.last_update_success is False
        assert report.call_count == 1


async def test_a_refused_token_is_retried_with_the_renewed_token(
    hass, api, entry, account
):
    """A renewed token is used again in the same refresh, not the next one."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    api.items["shop-1"].append(
        {"itemId": "bread", "itemName": "bread", "itemStatus": "ACTIVE", "version": 1}
    )
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.reset_mock()
        api.get_lists.side_effect = [
            AlexapyLoginError("401"),
            deepcopy(LISTS),
        ]
        await coordinator.async_refresh()

        assert login.refresh_access_token.await_count == 1
        assert api.get_lists.await_count == 2
        report.assert_not_called()
        assert coordinator.last_update_success
        assert hass.states.get(shop).state == "2"


async def test_a_refused_item_read_is_retried_with_the_renewed_token(
    hass, api, entry, account
):
    """A renewed token is used again for the items of a list at once."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    api.items["shop-1"].append(
        {"itemId": "bread", "itemName": "bread", "itemStatus": "ACTIVE", "version": 1}
    )
    refused = []

    async def _flaky_page(login, list_id, *, limit=100, next_token=None):
        if list_id == "shop-1" and not refused:
            refused.append(True)
            raise AlexapyLoginError("401")
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = _flaky_page
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_refresh()

        assert login.refresh_access_token.await_count == 1
        report.assert_not_called()
        assert "bread" in [item["uid"] for item in await _items(hass, shop)]


@pytest.mark.parametrize("during_validation", [True, False])
async def test_a_renewed_token_refused_on_the_retry_reports_a_relogin(
    hass, api, entry, account, during_validation
):
    """A renewed token refused at once reports a relogin, not a later poll."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    if during_validation:
        login.test_loggedin.side_effect = _refresh
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.reset_mock()
        api.get_lists.side_effect = [
            AlexapyLoginError("401"),
            AlexapyLoginError("401"),
        ]
        await coordinator.async_refresh()

        assert api.get_lists.await_count == 2
        assert login.refresh_access_token.await_count == int(not during_validation)
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)
        assert coordinator.last_update_success is False
        assert hass.states.get(shop).state == "1"


async def test_a_renewed_token_refused_on_an_item_retry_reports_a_relogin(
    hass, api, entry, account
):
    """An item read refused with the renewed token reports a relogin at once."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)

    async def _refusing_page(login, list_id, *, limit=100, next_token=None):
        if list_id == "shop-1":
            raise AlexapyLoginError("401")
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = _refusing_page
    api.get_list_items_page.reset_mock()
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_refresh()

        assert api.get_list_items_page.await_count == 4
        assert login.refresh_access_token.await_count == 1
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)
        assert hass.states.get(shop).state == "1"


async def test_a_failed_read_is_not_reported_as_a_success(hass, api, entry, account):
    """A failed List API read marks the update unsuccessful, cache kept."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    assert coordinator.last_update_success

    api.get_lists.side_effect = AlexapyConnectionError("down")
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert "shop-1" in coordinator.data
    assert hass.states.get(shop).state == "1"

    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert hass.states.get(shop).state == "1"


async def test_unsupported_marketplace_creates_nothing(hass, api, entry, account):
    """A marketplace without the list API gets no entities and no requests."""
    account["login_obj"].url = "amazon.nl"
    await _load(hass, entry)
    assert _entity_id(hass, entry, "shop-1") is None
    assert account[ACCOUNT_KEY].unsupported is True

    # A push does not ask for a read either.
    await account[ACCOUNT_KEY].async_request_refresh()
    async_fire_time_changed(hass, dt_util.utcnow() + LISTS_SCAN_INTERVAL * 2)
    await hass.async_block_till_done()
    api.get_lists.assert_not_awaited()


async def test_rejected_retail_endpoints_keep_the_cached_lists(
    hass, api, entry, account
):
    """A ValueError on a supported marketplace is a failed read, not unsupported."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    api.get_lists.side_effect = ValueError("Invalid Amazon retail URL")

    await account[ACCOUNT_KEY].async_refresh()

    assert account[ACCOUNT_KEY].unsupported is False
    assert account[ACCOUNT_KEY].last_update_success is False
    assert hass.states.get(shop).state == "1"
    assert "shop-1" in account[ACCOUNT_KEY].data


async def test_failed_read_without_push_polls_at_the_shorter_interval(
    hass, api, entry, account
):
    """A failed read sets the interval for the push state too, keeping the lists."""
    account["http2"] = MagicMock()
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL

    account["http2"] = None
    api.get_lists.side_effect = AlexapyConnectionError("offline")
    await coordinator.async_refresh()

    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH
    assert hass.states.get(shop).state == "1"


async def test_disabled_lists_keep_the_long_interval(hass, api, entry, account):
    """Neither a failed read nor a push close shortens it for disabled lists."""
    account["http2"] = MagicMock()
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    registry = er.async_get(hass)
    for list_id in ("shop-1", "todo-1", "custom-1"):
        registry.async_update_entity(
            _entity_id(hass, entry, list_id),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    await coordinator.async_refresh()
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_DISABLED

    account["http2"] = None
    coordinator.async_push_closed()
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_DISABLED

    api.get_lists.side_effect = AlexapyConnectionError("offline")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_DISABLED


async def test_interval_uses_the_entry_marketplace(hass, api, entry, account):
    """The polling interval resolves HTTP/2 for this entry's marketplace."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]

    with patch(
        "custom_components.alexa_media.todo.is_http2_enabled", return_value=True
    ) as http2:
        coordinator._set_interval()
        http2.assert_called_once_with(hass, EMAIL, "amazon.com")

    assert coordinator.update_interval == LISTS_SCAN_INTERVAL


async def test_polling_and_push_refresh(hass, api, entry, account):
    """Poll slowly while push is up, faster without it; push asks for a read."""
    account["http2"] = MagicMock()
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL

    account["http2"] = None
    await coordinator.async_refresh()
    assert coordinator.update_interval == LISTS_SCAN_INTERVAL_WITHOUT_PUSH

    api.get_lists.reset_mock()
    await coordinator.async_request_refresh()
    await coordinator.async_request_refresh()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=LISTS_REFRESH_COOLDOWN + 1)
    )
    await hass.async_block_till_done()
    # Two push events within the cooldown cause one read.
    api.get_lists.assert_awaited_once()


async def test_a_push_during_a_running_read_causes_another_read(
    hass, api, entry, account
):
    """A push that arrives while a read runs is not lost."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    started, release = asyncio.Event(), asyncio.Event()

    async def _slow_read(login, list_id, **kwargs):
        records = deepcopy(api.items[list_id])
        if list_id == "shop-1" and not started.is_set():
            started.set()
            await release.wait()
        return records

    api.read_items.side_effect = _slow_read
    api.get_lists.reset_mock()
    delay = timedelta(seconds=LISTS_REFRESH_COOLDOWN + 1)
    await coordinator.async_request_refresh()
    async_fire_time_changed(hass, dt_util.utcnow() + delay)
    await asyncio.wait_for(started.wait(), 1)

    # The list changes after the running read captured it, and the cooldown of
    # the second push ends while that read still runs.
    api.items["shop-1"].append(
        {"itemId": "tea", "itemName": "tea", "itemStatus": "ACTIVE", "version": 1}
    )
    await coordinator.async_request_refresh()
    async_fire_time_changed(hass, dt_util.utcnow() + delay)
    await asyncio.sleep(0)
    release.set()
    for _ in range(2):
        await asyncio.sleep(0)
        async_fire_time_changed(hass, dt_util.utcnow() + delay)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(shop).state == "2"
    assert api.get_lists.await_count == 2


async def test_unload_stops_the_lists(hass, api, entry, account):
    """Unloading removes the coordinator and stops polling."""
    await _load(hass, entry)
    assert ACCOUNT_KEY in account

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert ACCOUNT_KEY not in account
    api.get_lists.reset_mock()

    async_fire_time_changed(hass, dt_util.utcnow() + LISTS_SCAN_INTERVAL * 2)
    await hass.async_block_till_done()
    api.get_lists.assert_not_awaited()


async def test_relogin_uses_the_new_login(hass, api, entry, account):
    """The coordinator reads the login of the account at each request."""
    await _load(hass, entry)
    new_login = MagicMock(email=EMAIL, url="amazon.com")
    account["login_obj"] = new_login

    await account[ACCOUNT_KEY].async_refresh()

    assert api.get_lists.await_args.args[0] is new_login


async def test_lists_login_reads_runtime_data(hass):
    """The list coordinator reads the login from entry.runtime_data."""
    config_entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    config_entry.add_to_hass(hass)
    login = MagicMock(email=EMAIL)
    config_entry.runtime_data = AlexaRuntimeData(
        login_obj=login, config_entry=config_entry
    )

    coordinator = AlexaListsCoordinator(hass, config_entry)

    assert coordinator.login is login


@pytest.mark.parametrize("forwarded", [True, False])
async def test_entry_unload_unloads_the_lists_only_when_loaded(forwarded):
    """The account unload unloads the to-do platform it forwarded, and only then."""
    hass = MagicMock()
    hass.config_entries.async_forward_entry_unload = AsyncMock(return_value=True)
    account = make_runtime({"login_obj": MagicMock()})
    if forwarded:
        account["todo_forwarded"] = True
    install_account(hass, EMAIL, account)
    config_entry = MagicMock(data={"email": EMAIL}, runtime_data=None)
    with (
        patch("custom_components.alexa_media.ALEXA_COMPONENTS", []),
        patch("custom_components.alexa_media.DEPENDENT_ALEXA_COMPONENTS", []),
        patch(
            "custom_components.alexa_media.close_connections", new_callable=AsyncMock
        ),
    ):
        assert await alexa_media.async_unload_entry(hass, config_entry)

    unloaded = [
        call.args
        for call in hass.config_entries.async_forward_entry_unload.await_args_list
    ]
    assert unloaded == ([(config_entry, "todo")] if forwarded else [])
    assert "todo_forwarded" not in account


@pytest.mark.parametrize(
    "unload",
    [
        pytest.param(AsyncMock(return_value=False), id="not-unloaded"),
        pytest.param(AsyncMock(side_effect=RuntimeError("boom")), id="raised"),
    ],
)
async def test_a_failed_list_unload_keeps_the_account(unload):
    """If the to-do platform does not unload, the account stays loaded."""
    hass = MagicMock()
    hass.config_entries.async_forward_entry_unload = unload
    account = {"login_obj": MagicMock(), "todo_forwarded": True}
    account = install_account(hass, EMAIL, account)
    config_entry = account.get("config_entry")
    with patch(
        "custom_components.alexa_media.close_connections", new_callable=AsyncMock
    ) as close_connections:
        assert await alexa_media.async_unload_entry(hass, config_entry) is False

    unload.assert_awaited_once_with(config_entry, "todo")
    assert config_entry.runtime_data is account
    assert account["todo_forwarded"] is True
    close_connections.assert_not_awaited()


async def test_item_read_errors_keep_the_cached_items(hass, api, entry, account):
    """An exception while reading items, or a missing login, keeps the cache."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")

    api.items["shop-1"].clear()
    api.read_items.side_effect = AlexapyConnectionError("down")
    await coordinator.async_refresh()
    assert hass.states.get(shop).state == "1"
    assert "shop-1" in coordinator.data

    api.read_items.side_effect = lambda login, list_id, **kwargs: deepcopy(
        api.items[list_id]
    )
    account["login_obj"] = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert hass.states.get(shop).state == "1"
    assert "shop-1" in coordinator.data
    api.get_lists.reset_mock()
    with pytest.raises(HomeAssistantError, match="not loaded"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "add_item",
            {"item": "bread"},
            target={"entity_id": shop},
            blocking=True,
        )
    api.add_list_item.assert_not_awaited()


@pytest.mark.parametrize(
    "version",
    [
        pytest.param({}, id="missing"),
        pytest.param({"version": None}, id="none"),
        pytest.param({"version": " "}, id="blank"),
        pytest.param({"version": True}, id="bool"),
    ],
)
async def test_an_item_without_a_version_is_not_written(
    hass, api, entry, account, version
):
    """A write needs the item version; a missing one fails only that item."""
    api.items["shop-1"].insert(
        0, {"itemId": "bare", "itemName": "bare", "itemStatus": "ACTIVE", **version}
    )
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    api.read_items.reset_mock()

    with pytest.raises(HomeAssistantError, match="without a version"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "update_item",
            {"item": "bare", "rename": "bread"},
            target={"entity_id": shop},
            blocking=True,
        )
    api.update_list_item.assert_not_awaited()
    api.read_items.assert_awaited_once()

    with pytest.raises(HomeAssistantError, match="Unable to delete 1 of 2 items"):
        await hass.services.async_call(
            TODO_DOMAIN,
            "remove_item",
            {"item": ["bare", "milk"]},
            target={"entity_id": shop},
            blocking=True,
        )
    api.delete_list_item.assert_awaited_once_with(
        account["login_obj"], "shop-1", "milk", 7
    )


async def test_a_write_on_an_item_that_is_gone_raises(hass, api, entry):
    """An item missing from the cache has no version to write with."""
    from homeassistant.components.todo import TodoItem

    await _load(hass, entry)
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(
        _entity_id(hass, entry, "shop-1")
    )

    with pytest.raises(HomeAssistantError, match="not on the Alexa list"):
        await entity.async_update_todo_item(TodoItem(uid="gone", summary="gone"))
    api.update_list_item.assert_not_awaited()


async def test_login_errors_report_relogin_once_per_episode(hass, api, entry, account):
    """Reads and writes report a list API login failure once per episode."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]

    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)
        # The failed reads are unsuccessful, but the cached lists stay.
        assert coordinator.last_update_success is False
        assert hass.states.get(shop).state == "1"
        assert "shop-1" in coordinator.data

        api.add_list_item.side_effect = AlexapyLoginError("401")
        with pytest.raises(HomeAssistantError, match="Unable to add the item"):
            await hass.services.async_call(
                TODO_DOMAIN,
                "add_item",
                {"item": "bread"},
                target={"entity_id": shop},
                blocking=True,
            )
        report.assert_called_once()

        # A good read ends the episode; the next failure reports again.
        api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
        await coordinator.async_refresh()
        api.read_items.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        assert report.call_count == 2
        assert hass.states.get(shop).state == "1"


async def test_an_expired_token_is_renewed_without_a_relogin(hass, api, entry, account):
    """A list API login error after a restart renews the token, no relogin.

    The OAuth access token runs out while Home Assistant is stopped; AlexaPy
    then refuses the list API with "requires an active OAuth session" until
    test_loggedin() has renewed it.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    login = account["login_obj"]
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60

    async def _test_and_renew():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.test_loggedin = AsyncMock(side_effect=_test_and_renew)
    login.refresh_access_token = AsyncMock(return_value=True)

    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.reset_mock()
        api.get_lists.side_effect = [
            AlexapyLoginError("List API requires an active OAuth session"),
            deepcopy(LISTS),
        ]
        await coordinator.async_refresh()
        login.test_loggedin.assert_awaited_once()
        login.refresh_access_token.assert_not_awaited()
        assert hass.states.get(shop).state == "1"
        assert coordinator.last_update_success
        assert api.get_lists.await_count == 2
        report.assert_not_called()


@pytest.mark.parametrize(
    "outcome", [False, AlexapyError("network"), ClientError("network")]
)
async def test_a_login_that_cannot_be_renewed_reports_a_relogin(
    hass, api, entry, account, outcome
):
    """A relogin is reported when the login test fails or cannot be made."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(
        side_effect=outcome if isinstance(outcome, Exception) else None,
        return_value=outcome,
    )

    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)


async def test_a_readback_keeps_a_pending_push_refresh(hass, api, entry, account):
    """A write to one list does not cancel a refresh that a push requested."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    api.get_lists.reset_mock()

    await coordinator.async_request_refresh()
    await hass.services.async_call(
        TODO_DOMAIN,
        "add_item",
        {"item": "bread"},
        target={"entity_id": shop},
        blocking=True,
    )
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=LISTS_REFRESH_COOLDOWN + 1)
    )
    await hass.async_block_till_done()

    api.get_lists.assert_awaited_once()


def _paged(records, size=100):
    """Serve records like the list API: pages of `size` with a continuation token."""

    async def _page(login, list_id, *, limit=100, next_token=None):
        start = int(next_token or 0)
        end = start + size
        return {
            "itemInfoList": deepcopy(records[start:end]),
            "nextToken": str(end) if end < len(records) else None,
        }

    return _page


def _records(status, count, prefix):
    return [
        {
            "itemId": f"{prefix}{index}",
            "itemName": f"{prefix} {index}",
            "itemStatus": status,
            "version": 1,
        }
        for index in range(count)
    ]


async def test_a_long_history_of_completed_items_is_not_read(hass, api, entry):
    """Paging stops after the first page of only completed items."""
    # Open items come first, as the list API returns them.
    records = _records("ACTIVE", 30, "open") + _records("COMPLETE", 3588, "done")
    api.get_list_items_page.side_effect = _paged(records)
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")

    shop_reads = [
        call
        for call in api.get_list_items_page.await_args_list
        if call.args[1] == "shop-1"
    ]
    assert len(shop_reads) == 2
    assert hass.states.get(shop).state == "30"
    items = await _items(hass, shop)
    assert len([item for item in items if item["status"] == "completed"]) == 170


async def test_open_items_on_later_pages_are_read(hass, api, entry):
    """Pages that still hold open items are read to the end of the open items."""
    records = _records("ACTIVE", 105, "open") + _records("COMPLETE", 500, "done")
    api.get_list_items_page.side_effect = _paged(records)
    await _load(hass, entry)

    shop_reads = [
        call
        for call in api.get_list_items_page.await_args_list
        if call.args[1] == "shop-1"
    ]
    # Page 2 holds the last 5 open items, page 3 only completed ones.
    assert len(shop_reads) == 3
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "105"


async def test_clearing_completed_items_past_the_cutoff(hass, api, entry, caplog):
    """Clearing deletes the completed items the list shows and says what is left."""
    records = _records("ACTIVE", 30, "open") + _records("COMPLETE", 300, "done")
    api.get_list_items_page.side_effect = _paged(records)

    async def _delete(login, list_id, item_id, version):
        records[:] = [record for record in records if record["itemId"] != item_id]
        return True

    api.delete_list_item.side_effect = _delete
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    shown = {item["uid"] for item in await _items(hass, shop)}
    assert len(shown) == 200

    def _warnings():
        return [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "older completed items" in record.getMessage()
        ]

    # Deleting some completed items is no attempt to clear them; the readback
    # shows the next older one.
    await hass.services.async_call(
        TODO_DOMAIN,
        "remove_item",
        {"item": ["done0"]},
        target={"entity_id": shop},
        blocking=True,
    )
    assert not _warnings()

    api.delete_list_item.reset_mock()
    await hass.services.async_call(
        TODO_DOMAIN,
        "remove_completed_items",
        {},
        target={"entity_id": shop},
        blocking=True,
    )
    # Only the shown items are deleted, as the frontend's confirmation counts them.
    deleted = {call.args[2] for call in api.delete_list_item.await_args_list}
    assert deleted == {f"done{index}" for index in range(1, 171)}
    assert len(_warnings()) == 1
    assert "Removed the 170 completed items" in _warnings()[0].getMessage()
    # The readback shows the older completed items, now to the end of the list.
    items = await _items(hass, shop)
    assert len([item for item in items if item["status"] == "completed"]) == 129

    await hass.services.async_call(
        TODO_DOMAIN,
        "remove_completed_items",
        {},
        target={"entity_id": shop},
        blocking=True,
    )
    assert len(_warnings()) == 1
    assert hass.states.get(shop).state == "30"
    assert [
        item for item in await _items(hass, shop) if item["status"] == "completed"
    ] == []


@pytest.mark.parametrize(
    "page",
    [
        pytest.param(None, id="no-page"),
        pytest.param({"itemInfoList": "milk"}, id="not-a-list"),
        pytest.param({"itemInfoList": [{"itemName": "milk"}]}, id="no-item-id"),
        pytest.param(
            {"itemInfoList": [{"itemId": "", "itemName": "milk"}]}, id="empty-item-id"
        ),
        pytest.param(
            {"itemInfoList": [{"itemId": " ", "itemName": "milk"}]},
            id="blank-item-id",
        ),
        pytest.param({"itemInfoList": ["milk"]}, id="not-a-record"),
        pytest.param(
            {"itemInfoList": _records("ACTIVE", 1, "x"), "nextToken": 5},
            id="bad-token",
        ),
        pytest.param(
            {"itemInfoList": _records("COMPLETE", 1, "x"), "nextToken": 5},
            id="bad-token-on-a-completed-page",
        ),
    ],
)
async def test_a_malformed_item_page_keeps_the_cached_items(
    hass, api, entry, account, page
):
    """A malformed page is a failed read of that list, not a shorter list."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    custom = _entity_id(hass, entry, "custom-1")
    cached = await _items(hass, shop)
    api.get_list_items_page.side_effect = lambda login, list_id, **kwargs: (
        deepcopy(page) if list_id == "shop-1" else {"itemInfoList": []}
    )

    await account[ACCOUNT_KEY].async_refresh()

    assert hass.states.get(shop).state == "1"
    # The cached items stay, not a page that only has as many items.
    assert await _items(hass, shop) == cached
    assert hass.states.get(custom).state == "0"


@pytest.mark.parametrize(
    "second_page_status",
    [pytest.param("ACTIVE", id="open"), pytest.param("COMPLETE", id="completed")],
)
async def test_a_repeated_token_keeps_the_cached_items(
    hass, api, entry, account, second_page_status
):
    """A continuation token that comes back again ends the read as a failure."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    cached = await _items(hass, shop)

    async def _page(login, list_id, *, limit=100, next_token=None):
        status = "ACTIVE" if next_token is None else second_page_status
        return {"itemInfoList": _records(status, 1, list_id), "nextToken": "same"}

    api.get_list_items_page.side_effect = _page
    api.get_list_items_page.reset_mock()

    await account[ACCOUNT_KEY].async_refresh()

    assert hass.states.get(shop).state == "1"
    # The cached items stay, not the first page, which has as many open items.
    assert await _items(hass, shop) == cached
    tokens = [
        call.kwargs["next_token"]
        for call in api.get_list_items_page.await_args_list
        if call.args[1] == "shop-1"
    ]
    assert tokens == [None, "same"]


async def _update(hass, entity_id, data):
    await hass.services.async_call(
        TODO_DOMAIN,
        "update_item",
        data,
        target={"entity_id": entity_id},
        blocking=True,
    )


def _fail_reads(api, failing):
    """Let item reads fail while failing["shop-1"] is True."""
    original = api.read_items.side_effect

    def _read(login, list_id, **kwargs):
        if failing.get(list_id):
            raise AlexapyConnectionError("down")
        return original(login, list_id, **kwargs)

    api.read_items.side_effect = _read


async def test_update_after_an_unconfirmed_write_reads_the_list_first(hass, api, entry):
    """A status the cache cannot confirm is checked in Alexa, not taken as done."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    failing = {}
    _fail_reads(api, failing)

    async def _complete(login, list_id, item_id, version, *, name, completed):
        # Alexa applies the change, but the readback afterwards fails.
        api.items[list_id][0].update(itemStatus="COMPLETE", version=8)
        failing[list_id] = True
        return {"itemInfo": {"itemId": item_id}}

    api.update_list_item.side_effect = _complete
    await _update(hass, shop, {"item": "milk", "status": "completed"})
    # The cache still shows milk as open.
    assert {"summary": "milk", "status": "needs_action", "uid": "milk"} in (
        await _items(hass, shop)
    )

    failing["shop-1"] = False
    api.update_list_item.side_effect = None
    api.update_list_item.reset_mock()
    api.read_items.reset_mock()
    await _update(hass, shop, {"item": "milk", "status": "needs_action"})

    api.read_items.assert_awaited_once()
    api.update_list_item.assert_not_awaited()
    assert {"summary": "milk", "status": "completed", "uid": "milk"} in (
        await _items(hass, shop)
    )


async def _unconfirmed_after_alexa_change(hass, api, entry, account, **change):
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    failing = {"shop-1": True}
    _fail_reads(api, failing)
    api.items["shop-1"][0].update(version=8, **change)
    await account[ACCOUNT_KEY].async_refresh()
    failing["shop-1"] = False
    assert {"summary": "milk", "status": "needs_action", "uid": "milk"} in (
        await _items(hass, shop)
    )
    return shop


async def test_a_status_call_does_not_undo_a_rename_made_in_alexa(
    hass, api, entry, account
):
    """A status-only call carries the cached name; it must not rename the item back."""
    shop = await _unconfirmed_after_alexa_change(
        hass, api, entry, account, itemName="oat milk"
    )

    await _update(hass, shop, {"item": "milk", "status": "needs_action"})

    api.update_list_item.assert_not_awaited()
    assert {"summary": "oat milk", "status": "needs_action", "uid": "milk"} in (
        await _items(hass, shop)
    )


async def test_a_rename_call_does_not_reopen_an_item_completed_in_alexa(
    hass, api, entry, account
):
    """A rename-only call carries the cached status; it must not reopen the item."""
    shop = await _unconfirmed_after_alexa_change(
        hass, api, entry, account, itemStatus="COMPLETE"
    )

    await _update(hass, shop, {"item": "milk", "rename": "milk"})

    api.update_list_item.assert_not_awaited()
    assert {"summary": "milk", "status": "completed", "uid": "milk"} in (
        await _items(hass, shop)
    )


async def test_a_change_on_an_unconfirmed_list_with_an_old_version_is_reported(
    hass, api, entry, account
):
    """A real change on unconfirmed items goes out; Alexa refuses the old version.

    The failure is reported, and the read after it confirms the list, so the
    same change works on the next try.
    """
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    failing = {"shop-1": True}
    _fail_reads(api, failing)
    # Alexa checks off milk, which raises its version, while the read fails.
    api.items["shop-1"][0].update(itemStatus="COMPLETE", version=8)
    await account[ACCOUNT_KEY].async_refresh()
    failing["shop-1"] = False

    async def _versioned(login, list_id, item_id, version, *, name, completed):
        record = next(r for r in api.items[list_id] if r["itemId"] == item_id)
        if version != record["version"]:
            return None
        if name:
            record["itemName"] = name
        record["version"] = version + 1
        return {"itemInfo": {"itemId": item_id}}

    api.update_list_item.side_effect = _versioned

    with pytest.raises(HomeAssistantError, match="Unable to update the item"):
        await _update(hass, shop, {"item": "milk", "rename": "oat milk"})
    assert api.update_list_item.await_args.args[3] == 7

    await _update(hass, shop, {"item": "milk", "rename": "oat milk"})
    assert api.update_list_item.await_args.args[3] == 8
    assert {"summary": "oat milk", "status": "completed", "uid": "milk"} in (
        await _items(hass, shop)
    )


async def test_update_on_an_unconfirmed_list_fails_when_alexa_cannot_be_read(
    hass, api, entry, account
):
    """Without a read that confirms the item, the update is reported, not skipped."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    failing = {"shop-1": True}
    _fail_reads(api, failing)
    await account[ACCOUNT_KEY].async_refresh()

    with pytest.raises(HomeAssistantError, match="confirm its current state"):
        await _update(hass, shop, {"item": "milk", "status": "needs_action"})
    api.update_list_item.assert_not_awaited()


async def test_update_on_an_unconfirmed_list_without_a_change_sends_nothing(
    hass, api, entry, account
):
    """When the read confirms the cached status, nothing is sent."""
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    failing = {"shop-1": True}
    _fail_reads(api, failing)
    await account[ACCOUNT_KEY].async_refresh()
    failing["shop-1"] = False
    api.read_items.reset_mock()

    await _update(hass, shop, {"item": "milk", "status": "needs_action"})

    api.read_items.assert_awaited_once()
    api.update_list_item.assert_not_awaited()


async def test_a_custom_list_follows_a_rename_in_alexa(hass, api, entry, account):
    """A renamed custom list changes its name, not its entity ID."""
    await _load(hass, entry)
    custom = _entity_id(hass, entry, "custom-1")
    shop = _entity_id(hass, entry, "shop-1")
    shop_name = hass.states.get(shop).name
    assert hass.states.get(custom).name.endswith("Hardware store")

    renamed = deepcopy(LISTS)
    renamed[2]["listName"] = "Supplies"
    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(renamed)
    await account[ACCOUNT_KEY].async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(custom).name.endswith("Supplies")
    assert _entity_id(hass, entry, "custom-1") == custom
    assert hass.states.get(shop).name == shop_name


async def test_item_read_errors_name_the_list(hass, api, entry, account, caplog):
    """The log says which list could not be read."""
    await _load(hass, entry)
    _fail_reads(api, {"custom-1": True})
    caplog.set_level(logging.DEBUG, logger="custom_components.alexa_media.todo")

    await account[ACCOUNT_KEY].async_refresh()

    assert "Unable to read the items of Alexa list custom-1" in caplog.text
    assert "Unable to read the items of Alexa list shop-1" not in caplog.text


@pytest.mark.parametrize(
    ("renewed", "reported"),
    [
        (True, True),
        (False, True),
        (AlexapyError("network"), True),
        (TimeoutError(), True),
        (ValueError("Alexa API ClientSession is closed and unrecoverable."), True),
        (
            TypeError("int() argument must be a string or a number, not 'NoneType'"),
            True,
        ),
        (AttributeError("'NoneType' object has no attribute 'get'"), True),
    ],
)
async def test_cookies_alone_do_not_hide_an_expired_token(
    hass, api, entry, account, renewed, reported
):
    """A login that passes on its cookies still needs a valid access token.

    test_loggedin() succeeds on valid cookies and leaves an expired access
    token as it is. The token is renewed then and retried at once; a relogin
    is reported when that renewal fails or when the renewed token is refused
    again, so the list API cannot stay refused without a notice.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        if isinstance(renewed, Exception):
            raise renewed
        if renewed:
            login.access_token = "renewed"  # nosec B105
            login.expires_in = time.time() + 3600
        return renewed

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.side_effect = AlexapyLoginError(
            "List API requires an active OAuth session"
        )
        await coordinator.async_refresh()
        login.refresh_access_token.assert_awaited_once()
        assert report.called is reported


async def test_a_relogin_is_reported_once_for_reads_at_the_same_time(
    hass, api, entry, account
):
    """Two reads refused while the login is tested report one relogin."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    release = asyncio.Event()
    started = asyncio.Event()

    async def _slow_test():
        started.set()
        await release.wait()
        return False

    login.test_loggedin = AsyncMock(side_effect=_slow_test)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        first = hass.async_create_task(coordinator.async_report_login_error(login))
        await started.wait()
        second = hass.async_create_task(coordinator.async_report_login_error(login))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)


async def test_a_replaced_login_does_not_report_a_relogin(hass, api, entry, account):
    """A reauthentication during the login test keeps the old failure quiet.

    The login test can wait on the network. When a reauthentication replaces
    the account's login meanwhile, the old login's failure must not be reported:
    the relogin handler would reset the replacement. The unchanged login still
    reports.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    old = account["login_obj"]
    release = asyncio.Event()
    started = asyncio.Event()

    async def _slow_test():
        started.set()
        await release.wait()
        return False

    old.test_loggedin = AsyncMock(side_effect=_slow_test)
    new = MagicMock(name="replacement login")
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        task = hass.async_create_task(coordinator.async_report_login_error(old))
        await started.wait()
        account["login_obj"] = new
        release.set()
        await task
        report.assert_not_called()

        # The current login still reports its own failure.
        new.test_loggedin = AsyncMock(return_value=False)
        await coordinator.async_report_login_error(new)
        report.assert_called_once_with(hass, new, EMAIL, require_status=False)

        # An account unloaded during the test has no login left to reset.
        coordinator._relogin_reported = False  # pylint: disable=protected-access
        report.reset_mock()
        account["login_obj"] = None
        await coordinator.async_report_login_error(new)
        report.assert_not_called()


@pytest.mark.parametrize(
    ("token", "expires_from_now", "usable"),
    [
        ("token", None, True),
        ("token", 0, True),
        ("token", 3600, True),
        ("token", -3600, False),
        (None, 3600, False),
        ("", None, False),
    ],
)
def test_access_token_usable(token, expires_from_now, usable):
    """Only a token that is set and has not run out counts for the list API.

    The expiry is given relative to now and computed in the test: a time.time()
    in the parameters changes the test IDs on every collection, and pytest-xdist
    workers then disagree on the collected tests.
    """
    expires = expires_from_now and time.time() + expires_from_now
    login = MagicMock(access_token=token, expires_in=expires)
    assert _access_token_usable(login) is usable


async def test_the_token_is_renewed_under_the_oauth_lock(hass, api, entry, account):
    """The renewal holds the login's OAuth lock and checks the token again.

    test_loggedin() adopts a copy of the login's OAuth state under that lock;
    a renewal outside it could be overwritten with the old token. When another
    request renewed the token while this one waited for the lock, nothing is
    renewed again and no relogin is reported.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    lock = asyncio.Lock()
    login._oauth_lock = lock  # pylint: disable=protected-access
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105
    held = []

    async def _refresh():
        held.append(lock.locked())
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_report_login_error(login)
        assert held == [True]
        report.assert_not_called()

        # Another request renews the token while this one waits for the lock.
        login.access_token = "expired"  # nosec B105
        login.expires_in = time.time() - 60
        login.refresh_access_token.reset_mock()
        await lock.acquire()
        task = hass.async_create_task(coordinator.async_report_login_error(login))
        await asyncio.sleep(0)
        login.access_token = "renewed elsewhere"  # nosec B105
        login.expires_in = time.time() + 3600
        lock.release()
        await task
        login.refresh_access_token.assert_not_awaited()
        report.assert_not_called()


async def test_a_hanging_renewal_is_bounded(hass, api, entry, account):
    """A renewal that does not answer gives up and reports a relogin."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105
    never = asyncio.Event()

    async def _hang():
        await never.wait()

    login.refresh_access_token = AsyncMock(side_effect=_hang)
    with (
        patch("custom_components.alexa_media.todo.TOKEN_RENEWAL_TIMEOUT", 0.01),
        patch(
            "custom_components.alexa_media.todo.report_relogin_required",
            return_value=True,
        ) as report,
    ):
        await coordinator.async_report_login_error(login)
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)


async def test_cancelling_a_renewal_is_not_swallowed(hass, api, entry, account):
    """Cancelling the read cancels the renewal instead of reporting a relogin."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105
    started = asyncio.Event()

    async def _hang():
        started.set()
        await asyncio.Event().wait()

    login.refresh_access_token = AsyncMock(side_effect=_hang)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        task = hass.async_create_task(coordinator.async_report_login_error(login))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        report.assert_not_called()


async def test_an_expired_token_without_refresh_token_reports_a_relogin(
    hass, api, entry, account
):
    """Without a refresh token the expired access token cannot be renewed."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = None
    login.refresh_access_token = AsyncMock(return_value=True)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_report_login_error(login)
        login.refresh_access_token.assert_not_awaited()
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)


async def test_a_refused_token_that_has_not_run_out_is_renewed(
    hass, api, entry, account
):
    """The list API can refuse a token whose expiry is still ahead.

    The expiry does not prove that the token works: it is renewed. When the
    list API refuses the renewed token again in the same episode, it is not
    renewed once more; a relogin is reported instead.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105
    tokens = iter(["renewed", "renewed again"])

    async def _refresh():
        login.access_token = next(tokens)
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        login.refresh_access_token.assert_awaited_once()
        assert login.access_token == "renewed"  # nosec B105
        # The immediate retry with the renewed token is refused as well:
        # no second renewal, and a relogin is reported right away.
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)

        # The same episode is not reported again on the next poll.
        await coordinator.async_refresh()
        login.refresh_access_token.assert_awaited_once()
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)

        # A good read ends the episode; a later refusal renews again.
        api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
        await coordinator.async_refresh()
        api.get_lists.side_effect = AlexapyLoginError("401")
        await coordinator.async_refresh()
        assert login.refresh_access_token.await_count == 2
        assert login.access_token == "renewed again"  # nosec B105
        assert report.call_count == 2


async def test_a_refused_token_without_refresh_token_reports_a_relogin(
    hass, api, entry, account
):
    """A refused token that cannot be renewed ends in a relogin, expired or not."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = None
    login.refresh_access_token = AsyncMock(return_value=True)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_report_login_error(login)
        login.refresh_access_token.assert_not_awaited()
        report.assert_called_once_with(hass, login, EMAIL, require_status=False)


async def test_waiting_for_the_oauth_lock_is_bounded(hass, api, entry, account):
    """The renewal timeout also covers the wait for the OAuth lock."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    lock = asyncio.Lock()
    login._oauth_lock = lock  # pylint: disable=protected-access
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105
    login.refresh_access_token = AsyncMock(return_value=True)
    await lock.acquire()
    try:
        with (
            patch("custom_components.alexa_media.todo.TOKEN_RENEWAL_TIMEOUT", 0.01),
            patch(
                "custom_components.alexa_media.todo.report_relogin_required",
                return_value=True,
            ) as report,
        ):
            await coordinator.async_report_login_error(login)
            login.refresh_access_token.assert_not_awaited()
            report.assert_called_once_with(hass, login, EMAIL, require_status=False)
    finally:
        lock.release()


async def test_a_renewed_token_that_ran_out_is_renewed_again(hass, api, entry, account):
    """Without a good read in between, the token renewed in this episode can run out.

    Its expiry, not a refusal by Alexa, is the reason then: it is renewed again
    instead of reporting a relogin.
    """
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]
    login.test_loggedin = AsyncMock(return_value=True)
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105
    tokens = iter(["renewed", "renewed again"])

    async def _refresh():
        login.access_token = next(tokens)
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await coordinator.async_report_login_error(login)
        assert login.access_token == "renewed"  # nosec B105

        # No good read since; the renewed token runs out and is refused.
        login.expires_in = time.time() - 60
        await coordinator.async_report_login_error(login)
        assert login.refresh_access_token.await_count == 2
        assert login.access_token == "renewed again"  # nosec B105
        report.assert_not_called()


def _expired_login(account, renewal):
    """Give the account's login an access token that ran out while HA was stopped."""
    login = account["login_obj"]
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.refresh_token = "refresh"  # nosec B105

    async def _refresh():
        if isinstance(renewal, Exception):
            raise renewal
        if renewal:
            login.access_token = "renewed"  # nosec B105
            login.expires_in = time.time() + 3600
        return renewal

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    return login


def _lists_with_a_usable_token(login):
    """Answer like AlexaPy: refuse the list API without a usable access token."""

    def _get_lists(_login, **kwargs):
        if not login.access_token or login.expires_in <= time.time():
            raise AlexapyLoginError("List API requires an active OAuth session")
        return deepcopy(LISTS)

    return _get_lists


async def test_an_expired_token_is_renewed_before_the_first_read(
    hass, api, entry, account, caplog
):
    """After a restart the lists are read at once, without a failed first read."""
    login = _expired_login(account, True)
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    await _load(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    login.refresh_access_token.assert_awaited_once()
    api.get_lists.assert_awaited_once()
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"
    assert "Unable to read the Alexa lists" not in caplog.text


@pytest.mark.parametrize("renewal", [False, AlexapyError("network")])
async def test_a_failed_early_renewal_is_left_to_the_read(
    hass, api, entry, account, renewal
):
    """When the early renewal fails, the read fails and is retried as before."""
    login = _expired_login(account, renewal)
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    await _load(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    login.refresh_access_token.assert_awaited_once()
    api.get_lists.assert_awaited_once()
    assert _entity_id(hass, entry, "shop-1") is None


async def test_a_usable_token_is_not_renewed_before_a_read(hass, api, entry, account):
    """A token that has not run out is used as it is."""
    login = account["login_obj"]
    login.access_token = "renewed"  # nosec B105
    login.expires_in = time.time() + 3600
    login.refresh_token = "refresh"  # nosec B105
    login.refresh_access_token = AsyncMock(return_value=True)

    await _load(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    login.refresh_access_token.assert_not_awaited()
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"


async def test_the_early_renewal_is_tried_once(hass, api, entry, account):
    """The first read's retries don't renew again after a failed renewal."""
    login = _expired_login(account, False)
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    await _load(hass, entry)
    for delay in LISTS_DISCOVERY_RETRY_DELAYS:
        await _advance(hass, delay + 1)

    login.refresh_access_token.assert_awaited_once()


async def test_the_early_renewal_waits_for_the_alexapy_backoff(
    hass, api, entry, account
):
    """No renewal while AlexaPy waits after a failed refresh."""
    login = _expired_login(account, True)
    login._oauth_retry_at = time.monotonic() + 15 * 60
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    await _load(hass, entry)

    login.refresh_access_token.assert_not_awaited()


async def test_the_early_renewal_runs_right_after_a_cookie_login(
    hass, api, entry, account, caplog
):
    """A cookie login sets AlexaPy's retry time 60 s ahead: no failed refresh,
    so the token is renewed and the first read succeeds."""
    login = _expired_login(account, True)
    login._oauth_retry_at = time.monotonic() + 60
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    await _load(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    login.refresh_access_token.assert_awaited_once()
    api.get_lists.assert_awaited_once()
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "1"
    assert "Unable to read the Alexa lists" not in caplog.text


async def test_no_early_renewal_after_a_relogin_was_reported(hass, api, entry, account):
    """After a reported relogin, the first read's retries leave the token alone."""
    login = _expired_login(account, True)
    # AlexaPy's backoff after a failed refresh holds the first renewal back;
    # the read then fails.
    login._oauth_retry_at = time.monotonic() + 15 * 60
    api.get_lists.side_effect = _lists_with_a_usable_token(login)

    with patch(
        "custom_components.alexa_media.todo.report_relogin_required",
        return_value=True,
    ) as report:
        await _load(hass, entry)
        assert report.called
        login._oauth_retry_at = 0.0
        for delay in LISTS_DISCOVERY_RETRY_DELAYS:
            await _advance(hass, delay + 1)

    login.refresh_access_token.assert_not_awaited()


async def test_last_read_sensors_follow_complete_reads(
    hass, api, entry, account, read_sensors, freezer
):
    """A good read sets the read time and count; a failed read keeps both."""
    freezer.move_to(LAST_READ_CLOCK_START)
    first = dt_util.utcnow()
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _sensor_id(hass, entry, "shop-1")
    custom = _sensor_id(hass, entry, "custom-1")

    assert _read_at(hass, shop) == first
    attributes = hass.states.get(shop).attributes
    assert attributes[ATTR_LAST_READ_ITEMS] == 2
    assert attributes[ATTR_OLDER_COMPLETED_UNREAD] is False

    # The items of one list cannot be read: its read time and count stay,
    # while the other list moves on.
    freezer.tick(LISTS_SCAN_INTERVAL)
    second = dt_util.utcnow()
    api.items["custom-1"].append(
        {"itemId": "nails", "itemName": "nails", "itemStatus": "ACTIVE", "version": 1}
    )
    api.read_items.side_effect = lambda login, list_id, **kwargs: (
        None if list_id == "shop-1" else deepcopy(api.items[list_id])
    )
    await coordinator.async_refresh()
    assert _read_at(hass, shop) == first
    assert hass.states.get(shop).attributes[ATTR_LAST_READ_ITEMS] == 2
    assert _read_at(hass, custom) == second
    assert hass.states.get(custom).attributes[ATTR_LAST_READ_ITEMS] == 2

    # The whole read fails: every list keeps its read time.
    freezer.tick(LISTS_SCAN_INTERVAL)
    api.get_lists.side_effect = AlexapyConnectionError("down")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert _read_at(hass, shop) == first
    assert _read_at(hass, custom) == second

    # Recovery moves the read time on.
    freezer.tick(LISTS_SCAN_INTERVAL)
    third = dt_util.utcnow()
    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(LISTS)
    api.read_items.side_effect = lambda login, list_id, **kwargs: deepcopy(
        api.items[list_id]
    )
    await coordinator.async_refresh()
    assert _read_at(hass, shop) == third


def _use_translation_sentinels(monkeypatch):
    from homeassistant.helpers import entity_platform

    translation_owner = getattr(entity_platform, "PlatformData", None) or (
        entity_platform.EntityPlatform
    )
    real_get_translations = translation_owner._async_get_translations
    sentinels = {
        "last_read": "{list} · translated",
        "shopping_list_last_read": "Shopping · translated",
        "to_do_list_last_read": "To-do · translated",
    }

    async def _sentinel_translations(platform, language, category, integration):
        translations = await real_get_translations(
            platform, language, category, integration
        )
        if category == "entity" and integration == "alexa_media":
            translations = {
                **translations,
                **{
                    f"component.alexa_media.entity.sensor.{key}.name": value
                    for key, value in sentinels.items()
                },
            }
        return translations

    monkeypatch.setattr(
        translation_owner, "_async_get_translations", _sentinel_translations
    )
    return sentinels


async def test_last_read_sensor_name_uses_translations(
    hass, api, entry, account, read_sensors, monkeypatch
):
    """The sensor uses the translated name and the custom list name."""
    sentinels = _use_translation_sentinels(monkeypatch)
    await _load(hass, entry)
    registry = er.async_get(hass)
    shop = _sensor_id(hass, entry, "shop-1")
    todo = _sensor_id(hass, entry, "todo-1")
    custom = _sensor_id(hass, entry, "custom-1")

    assert registry.async_get(shop).translation_key == "shopping_list_last_read"
    assert registry.async_get(todo).translation_key == "to_do_list_last_read"
    assert registry.async_get(custom).translation_key == "last_read"
    assert (
        hass.states.get(shop)
        .attributes["friendly_name"]
        .endswith(sentinels["shopping_list_last_read"])
    )
    assert (
        hass.states.get(todo)
        .attributes["friendly_name"]
        .endswith(sentinels["to_do_list_last_read"])
    )
    assert (
        hass.states.get(custom)
        .attributes["friendly_name"]
        .endswith(sentinels["last_read"].format(list="Hardware store"))
    )

    renamed = deepcopy(LISTS)
    renamed[2]["listName"] = "Supplies"
    api.get_lists.side_effect = lambda login, **kwargs: deepcopy(renamed)
    await account[ACCOUNT_KEY].async_refresh()
    await hass.async_block_till_done()
    assert (
        hass.states.get(custom)
        .attributes["friendly_name"]
        .endswith(sentinels["last_read"].format(list="Supplies"))
    )


async def test_disabled_last_read_sensors_store_translated_registry_name(
    hass, api, entry, account, read_sensors, monkeypatch
):
    """Default-disabled sensors store the translated built-in list name."""
    sentinels = _use_translation_sentinels(monkeypatch)
    monkeypatch.setattr(
        AlexaListReadSensor, "_attr_entity_registry_enabled_default", False
    )
    await _load(hass, entry)
    registry = er.async_get(hass)

    expected = {
        "shop-1": (
            "shopping_list_last_read",
            sentinels["shopping_list_last_read"],
        ),
        "todo-1": (
            "to_do_list_last_read",
            sentinels["to_do_list_last_read"],
        ),
        "custom-1": (
            "last_read",
            sentinels["last_read"].format(list="Hardware store"),
        ),
    }
    for list_id, (translation_key, original_name) in expected.items():
        entity_id = _sensor_id(hass, entry, list_id)
        registry_entry = registry.async_get(entity_id)
        assert registry_entry.disabled is True
        assert registry_entry.translation_key == translation_key
        assert registry_entry.original_name == original_name
        assert registry_entry.unique_id == (
            f"{entry.entry_id}_list_{list_id}_last_read"
        )


async def test_a_poll_with_the_same_items_leaves_the_list_entity_unchanged(
    hass, api, entry, account, read_sensors, freezer
):
    """Only the read sensor moves; the to-do entity's state and attributes stay."""
    freezer.move_to(LAST_READ_CLOCK_START)
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    shop = _entity_id(hass, entry, "shop-1")
    before = hass.states.get(shop)

    freezer.tick(LISTS_SCAN_INTERVAL)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    after = hass.states.get(shop)
    assert after.state == before.state
    assert after.attributes == before.attributes
    assert after.last_changed == before.last_changed
    assert after.last_updated == before.last_updated
    assert _read_at(hass, _sensor_id(hass, entry, "shop-1")) == dt_util.utcnow()


async def test_a_readback_after_a_write_sets_the_read_time(
    hass, api, entry, read_sensors, freezer
):
    """The read after a change counts as a complete read."""
    freezer.move_to(LAST_READ_CLOCK_START)
    await _load(hass, entry)
    shop = _entity_id(hass, entry, "shop-1")
    sensor = _sensor_id(hass, entry, "shop-1")

    freezer.tick(SERVICE_READ_INTERVAL)
    api.items["shop-1"].append(
        {"itemId": "bread", "itemName": "bread", "itemStatus": "ACTIVE", "version": 1}
    )
    await hass.services.async_call(
        TODO_DOMAIN,
        "add_item",
        {"item": "bread"},
        target={"entity_id": shop},
        blocking=True,
    )
    assert _read_at(hass, sensor) == dt_util.utcnow()
    assert hass.states.get(sensor).attributes[ATTR_LAST_READ_ITEMS] == 3

    # A readback that fails keeps the time of the read before it.
    before = dt_util.utcnow()
    freezer.tick(SERVICE_READ_INTERVAL)
    api.read_items.side_effect = AlexapyConnectionError("down")
    await hass.services.async_call(
        TODO_DOMAIN,
        "add_item",
        {"item": "jam"},
        target={"entity_id": shop},
        blocking=True,
    )
    assert _read_at(hass, sensor) == before


async def test_the_read_sensor_reports_unread_completed_items(
    hass, api, entry, read_sensors
):
    """A read that stops before older completed items says so."""
    records = _records("ACTIVE", 16, "open") + _records("COMPLETE", 400, "done")
    api.get_list_items_page.side_effect = _paged(records)
    await _load(hass, entry)
    sensor = _sensor_id(hass, entry, "shop-1")

    attributes = hass.states.get(sensor).attributes
    # Two pages of 100: the open items and the newest completed ones.
    assert attributes[ATTR_LAST_READ_ITEMS] == 200
    assert attributes[ATTR_OLDER_COMPLETED_UNREAD] is True
    assert hass.states.get(_entity_id(hass, entry, "shop-1")).state == "16"


async def test_a_list_never_read_has_no_read_time(hass, api, entry, read_sensors):
    """Without a complete read there is no read time to report."""
    api.read_items.side_effect = lambda login, list_id, **kwargs: (
        None if list_id == "shop-1" else deepcopy(api.items[list_id])
    )
    await _load(hass, entry)
    shop = _sensor_id(hass, entry, "shop-1")

    assert hass.states.get(shop).state == STATE_UNKNOWN
    assert ATTR_LAST_READ_ITEMS not in hass.states.get(shop).attributes
    assert _read_at(hass, _sensor_id(hass, entry, "custom-1")) is not None


async def test_read_sensors_are_diagnostic_and_disabled_by_default(
    hass, api, entry, account
):
    """Only people who need the read time enable it."""

    async def _setup_sensors(hass, config_entry, async_add_entities):
        account["sensor_add_devices"] = async_add_entities
        return True

    account[WITH_SENSORS] = True
    with patch.object(alexa_sensor, "async_setup_entry", _setup_sensors):
        await _load(hass, entry)

    registry = er.async_get(hass)
    for list_id in ("shop-1", "todo-1", "custom-1"):
        entity = registry.async_get(_sensor_id(hass, entry, list_id))
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
        assert (
            entity.device_id
            == registry.async_get(_entity_id(hass, entry, list_id)).device_id
        )
    assert (
        "last_read" not in hass.states.get(_entity_id(hass, entry, "shop-1")).attributes
    )


async def test_lists_without_the_sensor_platform_get_no_read_sensors(hass, api, entry):
    """The to-do entities do not depend on the sensor platform."""
    await _load(hass, entry)

    assert _entity_id(hass, entry, "shop-1") is not None
    assert _sensor_id(hass, entry, "shop-1") is None


async def test_inventory_failure_invalidates_confirmation(hass, api, entry, account):
    """Keep the items and timestamp, but require confirmation before changes."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    before = coordinator.data["shop-1"]
    api.get_lists.side_effect = AlexapyConnectionError("down")
    await coordinator.async_refresh()
    kept = coordinator.data["shop-1"]
    assert not kept.confirmed
    assert kept.items == before.items
    assert kept.read_at == before.read_at
    shop = _entity_id(hass, entry, "shop-1")
    entity = hass.data["entity_components"][TODO_DOMAIN].get_entity(shop)
    assert entity.available
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await entity.async_move_todo_item("milk", None)


async def test_all_item_reads_failed(hass, api, entry, account):
    """Inventory discovery survives a complete item outage."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    before = coordinator.data["shop-1"]
    api.get_list_items_page.side_effect = AlexapyConnectionError("down")
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.data["shop-1"].items == before.items
    assert not coordinator.data["shop-1"].confirmed
    api.get_lists.side_effect = lambda login: [
        *deepcopy(LISTS),
        {"listId": "new-1", "listType": "CUSTOM", "listName": "New", "version": 1},
    ]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert _entity_id(hass, entry, "new-1") is not None
    api.get_lists.side_effect = lambda login: []
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data == {}


async def test_real_401_gate_does_not_block_other_lists(hass, api, entry, account):
    """AlexaPy rejects requests locally after a server refusal."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.expires_in = time.time() + 3600

    async def validate():
        login.status["login_successful"] = True
        return True

    async def page(login, list_id, **kwargs):
        if not login.status["login_successful"]:
            raise AlexapyLoginError("Login unsuccessful")
        if list_id == "shop-1":
            login.status["login_successful"] = False
            raise AlexapyLoginError("401")
        return {"itemInfoList": deepcopy(api.items[list_id])}

    login.test_loggedin.side_effect = validate
    api.get_list_items_page.side_effect = page
    with patch(
        "custom_components.alexa_media.todo.report_relogin_required", return_value=True
    ) as report:
        for _ in range(3):
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            assert coordinator.data["custom-1"].confirmed
            assert not coordinator.data["shop-1"].confirmed
        report.assert_called_once()
        login.refresh_access_token.assert_awaited_once()


async def test_refusal_after_token_replacement(hass, api, entry, account):
    """A delayed response must not renew the replacement token."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.expires_in = time.time() + 3600
    login.test_loggedin.return_value = True

    async def inventory(login):
        if login.access_token != "replacement":  # nosec B105
            login.access_token = "replacement"  # nosec B105
            raise AlexapyLoginError("401")
        return deepcopy(LISTS)

    api.get_lists.side_effect = inventory
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    login.refresh_access_token.assert_not_awaited()


@pytest.mark.parametrize("during_validation", [True, False])
async def test_login_replaced_during_renewal(
    hass, api, entry, account, during_validation
):
    """A successful renewal of a former login cannot authorize a retry."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.test_loggedin.return_value = True

    async def renew():
        account["login_obj"] = MagicMock()
        login.access_token = "replacement"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    if during_validation:
        login.test_loggedin.side_effect = renew
    else:
        login.refresh_access_token.side_effect = renew
    assert not await coordinator.async_report_login_error(login)
    if during_validation:
        login.refresh_access_token.assert_not_awaited()


async def test_report_during_order_save(hass, api, entry, account):
    """An earlier successful read cannot clear a newer report."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = account["login_obj"]

    async def save(*args):
        await coordinator.async_report_login_error(login)

    with (
        patch.object(coordinator.order, "async_reconcile", side_effect=save),
        patch(
            "custom_components.alexa_media.todo.report_relogin_required",
            return_value=True,
        ) as report,
    ):
        await coordinator.async_refresh()
        await coordinator.async_report_login_error(login)
        report.assert_called_once()


async def test_local_rejection_revalidates_without_renewal(hass, api, entry, account):
    """A locally blocked request did not present its token to Amazon."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.expires_in = time.time() + 3600
    login.status["login_successful"] = False

    async def validate():
        login.status["login_successful"] = True
        return True

    async def inventory(login):
        if not login.status["login_successful"]:
            raise AlexapyLoginError("Login unsuccessful")
        return deepcopy(LISTS)

    login.test_loggedin.side_effect = validate
    api.get_lists.side_effect = inventory
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    login.refresh_access_token.assert_not_awaited()


async def test_second_page_refuses_current_token(hass, api, entry, account):
    """The second page uses a different token from the first one."""
    await _load(hass, entry)
    coordinator = account[ACCOUNT_KEY]
    login = _expired_login(account, True)
    login.test_loggedin.return_value = True
    login.expires_in = time.time() + 3600

    async def page(login, list_id, *, next_token, **kwargs):
        if list_id == "shop-1" and login.access_token != "renewed":  # nosec B105
            if next_token:
                raise AlexapyLoginError("401")
            login.access_token = "second"  # nosec B105
            return {"itemInfoList": [], "nextToken": "next"}
        return {"itemInfoList": deepcopy(api.items[list_id])}

    api.get_list_items_page.side_effect = page
    await coordinator.async_refresh()
    assert coordinator.data["shop-1"].confirmed
    login.refresh_access_token.assert_awaited_once()


async def test_refused_token_expires_before_renewal(hass, api, entry, account):
    """A refresh can extend the lifetime without changing the token value."""
    await _load(hass, entry)
    login = _expired_login(account, True)
    login.access_token = "renewed"  # nosec B105
    login.test_loggedin.return_value = True
    assert await account[ACCOUNT_KEY].async_report_login_error(
        login, login.access_token
    )
    login.refresh_access_token.assert_awaited_once()
