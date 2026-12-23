"""Tests for the AlexaPy application registration name."""

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.alexa_media.registration import async_registration_app_name


@pytest.mark.parametrize(
    ("manifest_name", "expected"),
    [
        ("Alexa Media Player", "Alexa Media Player 1234****abcd"),
        ("Renamed Integration", "Renamed Integration 1234****abcd"),
        ("", "alexa_media 1234****abcd"),
    ],
)
async def test_registration_app_name(
    hass: HomeAssistant, manifest_name: str, expected: str
) -> None:
    """Use the current integration name and only a masked UUID suffix."""
    with patch(
        "custom_components.alexa_media.registration.async_get_integration",
        new_callable=AsyncMock,
    ) as get_integration:
        get_integration.return_value.name = manifest_name
        assert (
            await async_registration_app_name(hass, "1234567890abcdef1234567890ababcd")
            == expected
        )
    get_integration.assert_awaited_once_with(hass, "alexa_media")
