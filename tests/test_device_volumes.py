"""Tests for reading every Echo's speaker volume from allDeviceVolumes.

np/player usually has no volume for an idle Echo, so after a restart or reload
an idle Echo reported no volume until it played or its volume changed.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError
from alexapy import AlexaAPI
from homeassistant.config_entries import ConfigEntryState
import pytest
from test_update_data_timeout import (  # pylint: disable=unused-import
    DEVICE_SERIAL,
    _entry_with_registered_device,
    _sample_echo_device,
    amazon_api,
)

from custom_components.alexa_media.device_volumes import (
    ALL_DEVICE_VOLUMES_PATH,
    get_device_volumes,
)
from custom_components.alexa_media.media_player import AlexaClient


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration."""
    yield


REQUEST = "custom_components.alexa_media.device_volumes.AlexaAPI._static_request"


def _response(body, status=200):
    """Mock an HTTP response carrying a JSON body."""
    return MagicMock(status=status, json=AsyncMock(return_value=body))


def _volume(serial, volume, **extra):
    """Return one allDeviceVolumes entry as Amazon sends it."""
    return {
        "alertVolume": None,
        "deviceType": "A3RMGO6LYLH7YN",
        "dsn": serial,
        "error": None,
        "speakerMuted": False,
        "speakerVolume": volume,
        **extra,
    }


async def _read(response=None, side_effect=None):
    """Run get_device_volumes against a mocked request."""
    with patch(
        REQUEST, AsyncMock(return_value=response, side_effect=side_effect)
    ) as request:
        result = await get_device_volumes(MagicMock())
    return result, request


@pytest.mark.asyncio
async def test_reads_every_device_volume():
    """Each device's speaker volume is returned by serial."""
    body = {"volumes": [_volume("ECHO", 35), _volume("DOT", 0), _volume("PAIR", 100)]}

    result, request = await _read(_response(body))

    assert result == {"ECHO": 35, "DOT": 0, "PAIR": 100}
    assert request.call_args.args[0] == "get"
    assert request.call_args.args[2] == ALL_DEVICE_VOLUMES_PATH


@pytest.mark.asyncio
async def test_skips_malformed_and_failed_entries():
    """One bad entry is skipped without hiding the others."""
    body = {
        "volumes": [
            _volume("GOOD", 20),
            _volume("FAILED", 40, error="DEVICE_OFFLINE"),
            _volume("MISSING", None),
            _volume("TEXT", "30"),
            _volume("BOOL", True),
            _volume("HIGH", 101),
            _volume("LOW", -1),
            _volume("", 50),
            {"speakerVolume": 50},
            "not a dict",
        ]
    }

    result, _ = await _read(_response(body))

    assert result == {"GOOD": 20}


@pytest.mark.asyncio
async def test_empty_volume_list_is_a_valid_read():
    """An account without volumes reads as empty, not as a failure."""
    result, _ = await _read(_response({"volumes": []}))

    assert result == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
async def test_http_error_is_a_failed_read(status):
    """Unsupported, throttled and server errors keep the cached volumes."""
    result, _ = await _read(_response({"volumes": []}, status=status))

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [None, [], "text", {}, {"volumes": None}, {"volumes": {"ECHO": 1}}]
)
async def test_unexpected_payload_is_a_failed_read(body):
    """A malformed payload is a failure, not an empty account."""
    result, _ = await _read(_response(body))

    assert result is None


@pytest.mark.asyncio
async def test_invalid_json_is_a_failed_read():
    """A body that is not JSON is a failure."""
    response = MagicMock(status=200, json=AsyncMock(side_effect=ValueError("bad")))

    result, _ = await _read(response)

    assert result is None


@pytest.mark.asyncio
async def test_no_response_is_a_failed_read():
    """alexapy returns None when it could not send the request."""
    result, _ = await _read(None)

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ClientError("reset"), TimeoutError(), RuntimeError("unexpected")]
)
async def test_transport_errors_are_failed_reads(error):
    """Network and unexpected errors never escape into the account refresh."""
    result, _ = await _read(side_effect=error)

    assert result is None


def _client():
    """Return an AlexaClient attached to a mock hass, with no network."""
    login = MagicMock()
    login.email = "test@example.com"
    client = AlexaClient(None, login)
    client.hass = MagicMock()
    client.schedule_update_ha_state = MagicMock()
    return client


def _device(**extra):
    """Return the device dict a refresh reads."""
    return {
        "accountName": "Kitchen Echo",
        "deviceFamily": "ECHO",
        "deviceType": "A3RMGO6LYLH7YN",
        "serialNumber": DEVICE_SERIAL,
        "appDeviceList": [],
        "deviceOwnerCustomerId": "CUSTOMER",
        "softwareVersion": "1",
        "online": True,
        "capabilities": ["MUSIC_SKILL"],
        "clusterMembers": [],
        "parentClusters": [],
        "auth_info": {
            "authenticated": True,
            "canAccessPrimeMusicContent": False,
            "customerEmail": "test@example.com",
            "customerId": "CUSTOMER",
            "customerName": "Test",
        },
        **extra,
    }


@pytest.mark.asyncio
async def test_refresh_fills_in_an_unknown_volume():
    """An idle Echo with no volume takes its speaker volume."""
    client = _client()
    assert client.volume_level is None

    await client.refresh(_device(speaker_volume=35), skip_api=True)

    assert client.volume_level == 0.35


@pytest.mark.asyncio
async def test_refresh_keeps_a_known_volume():
    """A push or session volume is newer than the account read."""
    client = _client()
    client._media_vol_level = 0.6

    await client.refresh(_device(speaker_volume=35), skip_api=True)

    assert client.volume_level == 0.6


@pytest.mark.asyncio
async def test_refresh_follows_later_reads_of_its_own_volume():
    """A volume an earlier read set follows later reads, as without push."""
    client = _client()

    await client.refresh(_device(speaker_volume=35), skip_api=True)
    await client.refresh(_device(speaker_volume=20), skip_api=True)

    assert client.volume_level == 0.2


@pytest.mark.asyncio
async def test_refresh_keeps_a_volume_changed_since_the_last_read():
    """A push after a read is newer than the next, unchanged read."""
    client = _client()

    await client.refresh(_device(speaker_volume=35), skip_api=True)
    client._media_vol_level = 0.6
    await client.refresh(_device(speaker_volume=35), skip_api=True)

    assert client.volume_level == 0.6


@pytest.mark.asyncio
async def test_refresh_takes_a_changed_read_over_an_older_push():
    """A read that changed since the last one is newer than an earlier push."""
    client = _client()

    await client.refresh(_device(speaker_volume=35), skip_api=True)
    client._media_vol_level = 0.6
    await client.refresh(_device(speaker_volume=35), skip_api=True)
    assert client.volume_level == 0.6

    await client.refresh(_device(speaker_volume=20), skip_api=True)
    assert client.volume_level == 0.2


@pytest.mark.asyncio
async def test_refresh_fills_in_after_volume_was_cleared():
    """An unknown volume takes even an unchanged read."""
    client = _client()

    await client.refresh(_device(speaker_volume=35), skip_api=True)
    client._media_vol_level = None
    await client.refresh(_device(speaker_volume=35), skip_api=True)

    assert client.volume_level == 0.35


@pytest.mark.asyncio
async def test_refresh_without_speaker_volume_leaves_volume_unknown():
    """A device the read did not cover keeps an unknown volume."""
    client = _client()

    await client.refresh(_device(), skip_api=True)

    assert client.volume_level is None


@pytest.mark.asyncio
async def test_refresh_fills_in_a_zero_volume():
    """A volume of 0 is a real volume, not a missing one."""
    client = _client()

    await client.refresh(_device(speaker_volume=0), skip_api=True)

    assert client.volume_level == 0.0


async def test_account_refresh_keeps_volume_on_failed_read(hass, amazon_api):
    """The account stores each read, keeps it on failure and drops it when absent."""
    devices, _ = amazon_api
    # A new dict on every call, as from Amazon
    devices.side_effect = lambda *_: [_sample_echo_device()]
    entry, _ = _entry_with_registered_device(hass)

    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.alexa_media.get_device_volumes",
            AsyncMock(
                side_effect=[
                    {DEVICE_SERIAL: 35},
                    None,
                    {"OTHER": 10},
                    {DEVICE_SERIAL: 50},
                ]
            ),
        ) as volumes,
        patch.object(AlexaAPI, "get_notifications", AsyncMock(return_value=[])),
        patch("custom_components.alexa_media.asyncio.sleep", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        account = entry.runtime_data

        def stored():
            return account["devices"]["media_player"][DEVICE_SERIAL].get(
                "speaker_volume"
            )

        assert stored() == 35
        for expected in (35, None, 50):
            await account["coordinator"].async_refresh()
            await hass.async_block_till_done()
            assert stored() == expected

    assert volumes.await_count == 4
