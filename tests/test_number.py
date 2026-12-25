"""Tests for the alarm and notification volume number."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest
from runtime_test_helpers import install_account, make_runtime

from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.number import (
    AlexaDisplayBrightness,
    AlexaNotificationVolume,
    async_setup_entry,
    async_setup_platform,
)

EMAIL = "test@example.com"  # noqa: S105
SERIAL = "G090XXXXXXXXXXXX"


async def _drain_display_registration(account):
    """Wait for the tracked display registration tasks to finish.

    Exceptions propagate intentionally: a failed registration task must fail the
    test instead of letting a negative assertion pass for the wrong reason. The
    current registration task is included even after it leaves
    ``display_setup_tasks``, so a finished task cannot hide its exception.
    """
    tasks = set(account.get("display_setup_tasks", ()))
    for key in ("display_registration_number", "display_registration_switch"):
        task = account.get(key)
        if isinstance(task, asyncio.Task):
            tasks.add(task)
    if tasks:
        await asyncio.gather(*tasks)


@pytest.fixture
def mock_client():
    """Create a mock media player client."""
    client = MagicMock()
    client.available = True
    client.device_serial_number = SERIAL
    client.unique_id = SERIAL
    client.name = "Kitchen Echo"
    client._login = MagicMock(email=EMAIL)
    return client


@pytest.fixture
def mock_account_dict(mock_client):
    """Create a mock account record with one Echo that reports a volume."""
    return make_runtime(
        {
            "devices": {
                "media_player": {
                    SERIAL: {
                        "deviceType": "A3S5BH2HU6VAYF",
                        "notification_volume": 40,
                        "notification_software_version": "123456",
                    },
                    "OTHER": {"deviceType": "A3S5BH2HU6VAYF"},
                },
                "number": {SERIAL: {"notification_volume": True}},
            },
            "entities": {
                "media_player": {SERIAL: mock_client, "OTHER": MagicMock()},
                "number": {},
            },
        }
    )


@pytest.fixture
def mock_hass(mock_account_dict):
    """Create a mock hass object."""
    hass = MagicMock()
    install_account(hass, EMAIL, mock_account_dict)
    return hass


@pytest.fixture
def number(mock_hass, mock_client):
    """Create a number attached to the mock hass."""
    entity = AlexaNotificationVolume(mock_client)
    entity.hass = mock_hass
    entity.async_write_ha_state = MagicMock()
    return entity


@pytest.mark.asyncio
async def test_setup_creates_number_for_echo_with_volume(mock_hass, mock_account_dict):
    """Only the Echo that reported a volume gets a number."""
    with patch(
        "custom_components.alexa_media.number.add_devices",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_add_devices:
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())

    numbers = mock_account_dict["entities"]["number"]
    assert list(numbers) == [SERIAL]
    assert numbers[SERIAL].unique_id == f"{SERIAL}_notification_volume"
    assert mock_add_devices.call_args_list[0].args[1] == [numbers[SERIAL]]
    assert mock_add_devices.call_args_list[1].args[1] == []


@pytest.mark.asyncio
async def test_discovery_uses_the_marketplace_url(mock_hass, mock_account_dict):
    """Discovery selects the entry whose marketplace matches the config."""
    install_account(
        mock_hass,
        EMAIL,
        {"login_obj": MagicMock(email=EMAIL, url="amazon.co.uk")},
        url="amazon.co.uk",
    )
    with patch(
        "custom_components.alexa_media.number.add_devices",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_add_devices:
        assert await async_setup_platform(
            mock_hass,
            {},
            MagicMock(),
            discovery_info={"config": {"email": EMAIL, "url": "amazon.com"}},
        )

    assert list(mock_account_dict["entities"]["number"]) == [SERIAL]
    assert mock_add_devices.await_count == 1


@pytest.mark.asyncio
async def test_setup_returns_before_display_probe(
    mock_hass, mock_account_dict, mock_client
):
    """Notification volumes are added without waiting for display discovery."""
    mock_account_dict["login_obj"] = mock_client._login
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_display(*_args, **_kwargs):
        started.set()
        await release.wait()
        return MagicMock()

    submitted = []

    def add(entities, _):
        submitted.extend(entities)

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate is device,
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            side_effect=slow_display,
        ),
    ):
        setup_task = asyncio.create_task(
            async_setup_platform(mock_hass, {"email": EMAIL}, add)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert f"{SERIAL}_notification_volume" in {
                entity.unique_id for entity in submitted
            }
            # A regression that makes setup wait for the probe times out here
            # instead of hanging until the suite timeout.
            assert await asyncio.wait_for(setup_task, timeout=1)
        finally:
            release.set()
            await _drain_display_registration(mock_account_dict)

    assert any(isinstance(entity, AlexaDisplayBrightness) for entity in submitted)


@pytest.mark.asyncio
async def test_display_add_failure_recovers_within_number_setup(
    mock_hass, mock_account_dict, mock_client
):
    """A rejected brightness batch is retried without another setup call."""
    mock_account_dict["login_obj"] = mock_client._login
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    state = MagicMock()
    state.supports.return_value = True
    attempts = 0
    submitted = []
    entry = SimpleNamespace(data={"email": EMAIL}, options={})

    def add(entities, _):
        nonlocal attempts
        if any(isinstance(entity, AlexaDisplayBrightness) for entity in entities):
            attempts += 1
            if attempts == 1:
                raise RuntimeError("brightness add failed")
        submitted.extend(entities)

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate is device,
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            new_callable=AsyncMock,
            return_value=state,
        ),
        patch(
            "custom_components.alexa_media.number.DISPLAY_REGISTRATION_RETRY_DELAY", 0
        ),
    ):
        assert await async_setup_entry(mock_hass, entry, add)
        await _drain_display_registration(mock_account_dict)

    assert attempts == 2
    assert f"{SERIAL}_display_brightness" in mock_account_dict["entities"]["number"]
    assert any(isinstance(entity, AlexaDisplayBrightness) for entity in submitted)


@pytest.mark.asyncio
async def test_setup_retries_numbers_after_registration_failure(
    mock_hass, mock_account_dict, mock_client
):
    """Retry both numbers after a failed add and skip them after a successful add."""
    mock_account_dict["login_obj"] = mock_client._login
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    config = {"email": EMAIL}
    add_callback = MagicMock(side_effect=[RuntimeError("add failed"), None, None])
    numbers = mock_account_dict["entities"]["number"]
    display_state = MagicMock(client=mock_client)
    display_state.supports.return_value = True

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate is device,
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            new_callable=AsyncMock,
            return_value=display_state,
        ),
    ):
        assert not await async_setup_platform(mock_hass, config, add_callback)
        assert not numbers

        assert await async_setup_platform(mock_hass, config, add_callback)
        await _drain_display_registration(mock_account_dict)
        assert set(numbers) == {SERIAL, f"{SERIAL}_display_brightness"}
        assert add_callback.call_args_list[-2].args[0] == [numbers[SERIAL]]
        assert add_callback.call_args_list[-1].args[0] == [
            numbers[f"{SERIAL}_display_brightness"]
        ]

        add_callback.reset_mock()
        assert await async_setup_platform(mock_hass, config, add_callback)
        await _drain_display_registration(mock_account_dict)
        add_callback.assert_not_called()


@pytest.mark.asyncio
async def test_setup_retry_cancels_previous_display_registration(
    mock_hass, mock_account_dict, mock_client
):
    """A setup retry cancels the previous background registration."""
    mock_account_dict["login_obj"] = mock_client._login
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_display(*_args, **_kwargs):
        started.set()
        await release.wait()
        return MagicMock()

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate is device,
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            side_effect=slow_display,
        ),
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        await asyncio.wait_for(started.wait(), timeout=1)
        previous = mock_account_dict["display_registration_number"]

        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        await asyncio.wait_for(
            asyncio.gather(previous, return_exceptions=True), timeout=1
        )
        assert previous.cancelled()
        replacement = mock_account_dict["display_registration_number"]
        assert replacement is not previous

        release.set()
        await asyncio.wait_for(asyncio.gather(replacement), timeout=1)
        await _drain_display_registration(mock_account_dict)


@pytest.mark.asyncio
async def test_setup_skips_replaced_display_state(mock_hass, mock_account_dict):
    """A state replaced after the probe is not turned into a number."""
    mock_account_dict["login_obj"] = MagicMock()
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    unit = mock_account_dict["devices"]["media_player"]["OTHER"]
    mock_account_dict["display_states"] = {SERIAL: object()}
    state = MagicMock()

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate in (device, unit),
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            new_callable=AsyncMock,
            return_value=state,
        ),
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        await _drain_display_registration(mock_account_dict)

    assert f"{SERIAL}_display_brightness" not in mock_account_dict["entities"]["number"]


def test_value_is_read_from_coordinator_data(number, mock_account_dict):
    """The value follows the latest poll."""
    assert number.native_value == 40
    mock_account_dict["devices"]["media_player"][SERIAL]["notification_volume"] = 70
    assert number.native_value == 70


def test_availability_follows_the_device(number, mock_client, mock_account_dict):
    """The number is unavailable while the Echo is, and current when it returns."""
    assert number.available
    mock_client.available = False
    assert not number.available
    mock_account_dict["devices"]["media_player"][SERIAL]["notification_volume"] = 15
    mock_client.available = True
    assert number.available
    assert number.native_value == 15


def test_unavailable_without_volume(number, mock_account_dict):
    """The number is unavailable when the volume isn't known."""
    del mock_account_dict["devices"]["media_player"][SERIAL]["notification_volume"]
    assert not number.available


@pytest.mark.asyncio
async def test_set_value_calls_api(number, mock_client, mock_account_dict):
    """Setting the value sends the device's details and updates the state."""
    with patch(
        "custom_components.alexa_media.number.AlexaAPI.set_notification_volume",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_set:
        await number.async_set_native_value(25.0)

    mock_set.assert_awaited_once_with(
        mock_client._login, SERIAL, "A3S5BH2HU6VAYF", "123456", 25
    )
    assert number.native_value == 25
    number.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_set_value_failure_raises(number):
    """A failed set raises and keeps the old value."""
    with (
        patch(
            "custom_components.alexa_media.number.AlexaAPI.set_notification_volume",
            new_callable=AsyncMock,
            return_value=False,
        ),
        pytest.raises(HomeAssistantError),
    ):
        await number.async_set_native_value(25.0)

    assert number.native_value == 40
    number.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_setup_survives_device_added_during_probe(
    mock_hass, mock_account_dict, mock_client
):
    """A discovery insert during the probe does not break the snapshot loop."""
    mock_account_dict["login_obj"] = mock_client._login
    device = mock_account_dict["devices"]["media_player"][SERIAL]
    display_state = MagicMock(client=mock_client)
    display_state.supports.return_value = True

    async def add_during_probe(*_args, **_kwargs):
        mock_account_dict["devices"]["media_player"]["NEW"] = {
            "serialNumber": "NEW",
            "deviceAccountId": "new-id",
        }
        return display_state

    with (
        patch(
            "custom_components.alexa_media.number.can_probe_display",
            side_effect=lambda candidate: candidate is device,
        ),
        patch(
            "custom_components.alexa_media.number.async_get_display_state",
            side_effect=add_during_probe,
        ),
    ):
        assert await async_setup_platform(mock_hass, {"email": EMAIL}, MagicMock())
        await _drain_display_registration(mock_account_dict)

    assert f"{SERIAL}_display_brightness" in mock_account_dict["entities"]["number"]
