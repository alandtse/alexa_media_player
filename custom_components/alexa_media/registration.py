"""Identify this integration's AlexaPy application registration."""

from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN


async def async_registration_app_name(hass: HomeAssistant, uuid: str) -> str:
    """Return the manifest name and a short, masked registration identifier."""
    integration = await async_get_integration(hass, DOMAIN)
    name = integration.name or DOMAIN
    return f"{name} {uuid[:4]}****{uuid[-4:]}"
