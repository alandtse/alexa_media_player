"""Account-scoped GraphQL control for smart-home entities."""

from collections.abc import Callable

from alexapy import AlexaAPI
from homeassistant.exceptions import HomeAssistantError

from .const import DATA_ALEXAMEDIA


async def async_control_gql(
    entity, power_on, *, on_accepted: Callable[[], None] | None = None, **kwargs
):
    """Send a GraphQL command and reconcile it through coordinator state.

    Return False when GraphQL control is unavailable for this entity.
    Call on_accepted before requesting a confirmation refresh.
    """
    setter = getattr(AlexaAPI, "set_light_state_gql", None)
    if not callable(setter):
        return False
    account = entity.hass.data[DATA_ALEXAMEDIA]["accounts"].get(entity._login.email)
    if not account or account.get("login_obj") is not entity._login:
        raise HomeAssistantError("Alexa smart-home control requires the current login")
    snapshot = account.get("control_endpoint_snapshot")
    if snapshot is None:
        return False
    snapshot_login, endpoints = snapshot
    if snapshot_login is not entity._login:
        raise HomeAssistantError("Alexa GraphQL endpoint discovery is unavailable")

    # Discovery stores explicit, validated legacy ID to endpoint ID pairs.
    matches = {
        row["id"]
        for row in endpoints
        if row["legacyAppliance"]["entityId"] == entity.alexa_entity_id
    }
    if not matches:
        return False
    if len(matches) > 1:
        raise HomeAssistantError(
            "Alexa discovery returned multiple GraphQL endpoints for this device"
        )
    try:
        accepted = await setter(
            entity._login,
            entity.alexa_entity_id,
            power_on,
            endpoints=endpoints,
            **kwargs,
        )
        if accepted is True and on_accepted is not None:
            on_accepted()
    finally:
        debouncer = account.get("confirm_refresh_debouncer")
        if debouncer:
            await debouncer.async_call()
        else:
            await entity.coordinator.async_request_refresh()
    if accepted is not True:
        raise HomeAssistantError("Alexa did not confirm every smart-home operation")
    return True
