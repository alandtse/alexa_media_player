"""Tests for locally persisted Alexa list ordering."""

import asyncio
from unittest.mock import AsyncMock, patch

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
import pytest

from custom_components.alexa_media.todo_order import TodoOrder, async_remove_order


@pytest.mark.parametrize(
    ("uid", "previous", "expected"),
    [
        ("c", None, ["c", "a", "b"]),
        ("a", "c", ["b", "c", "a"]),
        ("c", "a", ["a", "c", "b"]),
        ("a", "b", ["b", "a", "c"]),
    ],
)
async def test_move(hass, uid, previous, expected):
    """A move persists the new order and leaves other lists untouched."""
    order = TodoOrder(hass, "entry")
    await order.async_load()
    assert await order.async_move("list", ["a", "b", "c"], uid, previous)
    assert order.ordered("list", ["a", "b", "c"]) == expected
    restored = TodoOrder(hass, "entry")
    await restored.async_load()
    assert restored.ordered("list", ["a", "b", "c"]) == expected
    assert restored.ordered("other", ["c", "a"]) == ["c", "a"]


async def test_reconcile(hass):
    """New and reopened items are appended; removed items are forgotten."""
    order = TodoOrder(hass, "entry")
    await order.async_move("list", ["a", "b", "c"], "c", None)
    await order.async_reconcile("list", ["a", "b", "d"])
    assert order.ordered("list", ["a", "b", "d"]) == ["a", "b", "d"]
    await order.async_reconcile("list", ["c", "a", "b", "d"])
    assert order.ordered("list", ["c", "a", "b", "d"]) == ["a", "b", "d", "c"]
    restored = TodoOrder(hass, "entry")
    await restored.async_load()
    assert restored.ordered("list", ["c", "a", "b", "d"]) == ["a", "b", "d", "c"]


async def test_noop_and_unknown(hass):
    """Unchanged moves do not create storage and invalid IDs raise."""
    order = TodoOrder(hass, "entry")
    with patch.object(order._store, "async_save", new_callable=AsyncMock) as save:
        assert not await order.async_move("list", ["a", "b"], "a", None)
        assert not await order.async_move("list", ["a", "b"], "a", "a")
        with pytest.raises(HomeAssistantError):
            await order.async_move("list", ["a"], "missing", None)
        with pytest.raises(HomeAssistantError):
            await order.async_move("list", ["a"], "a", "missing")
        save.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [[], {}, {"lists": []}, {"lists": {"list": ["a", "a"]}}, {"lists": {"list": [1]}}],
)
async def test_invalid_storage_is_not_overwritten(hass, data, caplog):
    """Unexpected data cannot silently be replaced by a new order."""
    order = TodoOrder(hass, "entry")
    with patch.object(order._store, "async_load", AsyncMock(return_value=data)):
        await order.async_load()
    assert "local Alexa list order: invalid data" in caplog.text
    with pytest.raises(HomeAssistantError, match="stored data could not be loaded"):
        await order.async_move("list", ["a", "b"], "b", None)


@pytest.mark.parametrize("error", [OSError("disk"), HomeAssistantError("storage")])
async def test_load_failure_preserves_storage(hass, error, caplog):
    """A failed load disables writes rather than overwriting unknown data."""
    order = TodoOrder(hass, "entry")
    with (
        patch.object(order._store, "async_load", AsyncMock(side_effect=error)),
        patch.object(order._store, "async_save", new_callable=AsyncMock) as save,
    ):
        await order.async_load()
        assert order.ordered("list", ["a", "b"]) == ["a", "b"]
        with pytest.raises(HomeAssistantError, match="could not be loaded"):
            await order.async_move("list", ["a", "b"], "b", None)
        save.assert_not_awaited()
    assert "Unable to load the local Alexa list order" in caplog.text


async def test_failed_save_does_not_change_order(hass):
    """An exception while saving leaves the previous in-memory order intact."""
    order = TodoOrder(hass, "entry")
    with patch.object(
        order._store, "async_save", AsyncMock(side_effect=OSError("disk"))
    ):
        with pytest.raises(HomeAssistantError, match="Unable to save"):
            await order.async_move("list", ["a", "b"], "b", None)
    assert not order.customized("list")


async def test_write_error_only_logged_by_home_assistant_fails_the_move(hass):
    """``Store.async_save`` swallows a write error; the move must not."""
    order = TodoOrder(hass, "entry")
    with patch.object(Store, "_async_write_data", side_effect=WriteError("disk")):
        with pytest.raises(HomeAssistantError, match="Unable to save"):
            await order.async_move("list", ["a", "b"], "b", None)
    assert not order.customized("list")

    assert await order.async_move("list", ["a", "b"], "b", None)
    assert order.ordered("list", ["a", "b"]) == ["b", "a"]


async def test_remove_and_entry_isolation(hass):
    """Removing one entry does not remove another entry's order."""
    first = TodoOrder(hass, "first")
    second = TodoOrder(hass, "second")
    await first.async_move("list", ["a", "b"], "b", None)
    await second.async_move("list", ["a", "b"], "b", None)
    await async_remove_order(hass, "first")
    first = TodoOrder(hass, "first")
    second = TodoOrder(hass, "second")
    await first.async_load()
    await second.async_load()
    assert not first.customized("list")
    assert second.ordered("list", ["a", "b"]) == ["b", "a"]


async def test_concurrent_moves(hass):
    """Concurrent moves cannot overwrite each other's changes."""
    order = TodoOrder(hass, "entry")
    results = await asyncio.gather(
        order.async_move("list", ["a", "b", "c", "d"], "d", None),
        order.async_move("list", ["a", "b", "c", "d"], "c", "d"),
    )
    assert all(results)
    assert order.ordered("list", ["a", "b", "c", "d"]) in (
        ["d", "c", "a", "b"],
        ["d", "a", "b", "c"],
    )
