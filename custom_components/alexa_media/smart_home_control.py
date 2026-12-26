"""Account-scoped GraphQL control for smart-home entities."""

from collections.abc import Callable
from contextlib import AsyncExitStack
from functools import partial
import logging

from alexapy import AlexaAPI
from homeassistant.exceptions import HomeAssistantError

from .discovery_routing import discovery_routing
from .helpers import get_account_or_none

_LOGGER = logging.getLogger(__name__)


def control_owner(entity):
    """Return the current authentication and endpoint ownership, if available."""
    account = (
        get_account_or_none(
            entity.hass, entity._login.email, getattr(entity._login, "url", None)
        )
        if entity.hass is not None
        else None
    )
    if account is None:
        return None
    routing = discovery_routing(account)
    return routing.owner, routing.endpoint_epochs.get(entity.alexa_entity_id)


def control_endpoint_pending(entity):
    """Return whether discovery still holds a previously mapped control."""
    account = (
        get_account_or_none(
            entity.hass, entity._login.email, getattr(entity._login, "url", None)
        )
        if entity.hass is not None
        else None
    )
    return account is not None and (
        entity.alexa_entity_id in discovery_routing(account).pending_endpoint_ids
    )


async def async_control_gql(
    entity,
    power_on,
    *,
    on_accepted: Callable[[], None] | None = None,
    confirmation: AsyncExitStack | None = None,
    **kwargs,
):
    """Send a GraphQL command and reconcile it through coordinator state.

    Return False when GraphQL control is unavailable for this entity.
    Call on_accepted before requesting a confirmation refresh.
    A caller can defer confirmation until after releasing its command lock.
    """
    setter = getattr(AlexaAPI, "set_light_state_gql", None)
    if not callable(setter):
        return False
    login = entity._login

    def current_account():
        return get_account_or_none(
            entity.hass, login.email, getattr(login, "url", None)
        )

    account = current_account()
    if not account or account.get("login_obj") is not login:
        raise HomeAssistantError("Alexa smart-home control requires the current login")
    routing = discovery_routing(account)
    owner = routing.owner
    epoch = routing.endpoint_epochs.get(entity.alexa_entity_id)
    if entity.alexa_entity_id in routing.pending_endpoint_ids:
        raise HomeAssistantError("Alexa GraphQL endpoint discovery is unavailable")
    snapshot = account.get("control_endpoint_snapshot")
    if snapshot is None:
        return False
    snapshot_login, endpoints = snapshot
    if snapshot_login is not login:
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

    async def refresh(_exc_type, dispatch_error, _traceback):
        try:
            debouncer = account.get("confirm_refresh_debouncer")
            if debouncer:
                await debouncer.async_call()
            else:
                await entity.coordinator.async_request_refresh()
        except Exception as confirmation_error:
            if dispatch_error is None:
                raise
            _LOGGER.warning(
                "Alexa smart-home confirmation also failed after a command error for %s (%s)",
                getattr(entity, "entity_id", None) or "an unregistered entity",
                type(confirmation_error).__name__,
            )

    async with AsyncExitStack() as local_confirmation:
        stack = confirmation if confirmation is not None else local_confirmation
        stack.push_async_exit(refresh)
        color = kwargs.get("color")
        if color is not None and color[2] is None:
            raise HomeAssistantError(
                "Alexa GraphQL colour control requires a known or explicit brightness"
            )
        accepted = await setter(
            login,
            entity.alexa_entity_id,
            power_on,
            endpoints=endpoints,
            **kwargs,
        )
        if accepted is not True:
            raise HomeAssistantError("Alexa did not confirm every smart-home operation")
        if (
            current_account() is not account
            or discovery_routing(account).owner is not owner
            or routing.endpoint_epochs.get(entity.alexa_entity_id) is not epoch
        ):
            raise HomeAssistantError("Alexa login changed during smart-home control")
        if on_accepted is not None:
            on_accepted()
    return True


def verify_legacy_control_owner(entity, dispatched_owner, confirmation):
    """Do not attribute a late Phoenix acknowledgement to a replacement route."""
    if control_owner(entity) != dispatched_owner:
        confirmation.push_async_exit(partial(refresh_after_refusal, entity))
        raise HomeAssistantError(
            "Alexa control route changed during smart-home control"
        )


async def refresh_after_refusal(entity, _exc_type, dispatch_error, _traceback):
    """Reconcile a refused legacy command without replacing its error."""
    try:
        await entity.coordinator.async_request_refresh()
    except Exception as refresh_error:
        if dispatch_error is None:
            raise
        _LOGGER.warning(
            "Alexa smart-home refresh also failed after a legacy command error for %s (%s)",
            getattr(entity, "entity_id", None) or "an unregistered entity",
            type(refresh_error).__name__,
        )
