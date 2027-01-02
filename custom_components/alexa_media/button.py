"""
Alexa Devices buttons.

SPDX-License-Identifier: Apache-2.0

For more details about this platform, please refer to the documentation at
https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639
"""

import asyncio
from copy import deepcopy
import logging

from aiohttp import ClientError
from alexapy import AlexaAPI, AlexapyConnectionError, AlexapyLoginError
from alexapy.const import DEFAULT_LOCALE
from alexapy.errors import AlexapyTooManyRequestsError
from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import CONF_EMAIL, CONF_URL
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from . import DOMAIN, account_device_identifier
from .const import CONF_QUEUE_DELAY, DEFAULT_QUEUE_DELAY
from .helpers import (
    add_devices,
    async_restart_device,
    config_entry_config,
    get_account,
    get_account_for_entry_or_email,
    hide_email,
    mark_platform_ready,
    report_relogin_required,
    safe_get,
)

_LOGGER = logging.getLogger(__name__)

ROUTINES_TIMEOUT = 30
ROUTINE_ENABLED = "ENABLED"


def _enabled_routine_name(automation) -> str | None:
    """Return the name of an enabled routine, or None if it can't be run."""
    if not isinstance(automation, dict) or automation.get("status") != ROUTINE_ENABLED:
        return None
    name = automation.get("name")
    return name if isinstance(name, str) else None


async def async_setup_platform(hass, config, add_devices_callback, discovery_info=None):
    """Set up the Alexa button platform."""
    account = None
    if config:
        account = config.get(CONF_EMAIL)
    if account is None and discovery_info:
        account = safe_get(discovery_info, ["config", CONF_EMAIL])
    if account is None:
        raise ConfigEntryNotReady

    account_url = (config or {}).get(CONF_URL)
    if not account_url and discovery_info:
        account_url = safe_get(discovery_info, ["config", CONF_URL])
    account_dict = get_account(hass, account, account_url)
    account_dict["button_add_devices"] = add_devices_callback
    config_entry = account_dict.get("config_entry")
    entities = account_dict.setdefault("entities", {})
    buttons = entities.setdefault("button", {})
    staged: dict[str, ButtonEntity] = {}

    for key, device in account_dict["devices"]["media_player"].items():
        if "ALEXA_DEVICE_REBOOT" not in device.get("capabilities", []):
            continue
        if key in buttons:
            continue

        client = account_dict["entities"]["media_player"].get(key)
        if client is None:
            _LOGGER.debug(
                "%s: Media player %s not loaded yet; delaying button setup",
                hide_email(account),
                key,
            )
            raise ConfigEntryNotReady

        staged[key] = AlexaRestartButton(client, device)

    login_obj = account_dict["login_obj"]
    try:
        async with asyncio.timeout(ROUTINES_TIMEOUT):
            automations = await AlexaAPI.get_automations(login_obj)
    except AlexapyLoginError:
        report_relogin_required(hass, login_obj, account)
        automations = None
    except (
        AlexapyConnectionError,
        AlexapyTooManyRequestsError,
        ClientError,
        TimeoutError,
    ) as ex:
        _LOGGER.debug("%s: Alexa routines fetch failed: %r", hide_email(account), ex)
        automations = None
    if automations is None:
        _LOGGER.warning("%s: Unable to fetch Alexa routines", hide_email(account))
        automations = []
    for automation in automations:
        if not isinstance(automation, dict):
            continue
        automation_id = automation.get("automationId")
        name = _enabled_routine_name(automation)
        if not automation_id or name is None or automation_id in buttons:
            continue
        staged[automation_id] = AlexaRoutineButton(
            account_dict, config_entry, automation_id, name
        )

    added = await add_devices(
        hide_email(account), list(staged.values()), add_devices_callback
    )
    if added:
        buttons.update(staged)
        mark_platform_ready(account_dict, "button")
    return added


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Set up the Alexa button platform by config_entry."""
    return await async_setup_platform(
        hass, config_entry_config(config_entry), async_add_devices, discovery_info=None
    )


async def async_unload_entry(hass, entry) -> bool:
    """Unload the Alexa button platform."""
    account_dict = get_account_for_entry_or_email(hass, entry)
    _LOGGER.debug("Attempting to unload buttons")
    for button in account_dict.get("entities", {}).get("button", {}).values():
        await button.async_remove()
    return True


class AlexaRestartButton(ButtonEntity):
    """Restart button for an Echo device."""

    _attr_has_entity_name = True
    _attr_translation_key = "restart"
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, client, device) -> None:
        """Initialize the restart button."""
        self._client = client
        self._device_type = device["deviceType"]
        self._attr_unique_id = f"{client.unique_id}_restart"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, client.unique_id)},
        }

    @property
    def available(self) -> bool:
        """Return whether the Echo is available."""
        return bool(self._client.available)

    @property
    def _client_name(self) -> str:
        """Return the friendly name across older and newer media players."""
        return getattr(self._client, "device_name", None) or self._client.name

    async def async_added_to_hass(self) -> None:
        """Track media player availability changes."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{DOMAIN}_{hide_email(self._client._login.email)}"[0:32],
                self._handle_client_state,
            )
        )

    @callback
    def _handle_client_state(self, _event) -> None:
        """Refresh the button when its media player state changes."""
        self.async_write_ha_state()

    async def async_press(self) -> None:
        """Restart the Echo."""
        self._client.check_login_changes()
        try:
            success = await async_restart_device(
                self._client._login,
                self._device_type,
                self._client.device_serial_number,
            )
        except AlexapyLoginError as err:
            report_relogin_required(
                self.hass, self._client._login, self._client._login.email
            )
            raise HomeAssistantError(
                f"Unable to restart {self._client_name}: {err}"
            ) from err
        except AlexapyConnectionError as err:
            raise HomeAssistantError(
                f"Unable to restart {self._client_name}: {err}"
            ) from err

        if not success:
            raise HomeAssistantError(f"Unable to restart {self._client_name}")


class AlexaRoutineButton(ButtonEntity):
    """A button that runs an Alexa routine."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:play-circle-outline"
    _attr_entity_category = None

    def __init__(self, account_dict, config_entry, automation_id, name):
        """Initialize the Alexa routine button."""
        self._account_dict = account_dict
        self._automation_id = automation_id
        self._attr_unique_id = f"{config_entry.entry_id}_routine_{automation_id}"
        self._attr_name = name
        self._attr_device_info = dr.DeviceInfo(
            identifiers={account_device_identifier(config_entry)},
        )

    def _pick_echo(self):
        """Return an Echo to run the routine from."""
        clients = self._account_dict["entities"]["media_player"]
        last_called = (self._account_dict.get("last_called") or {}).get("serialNumber")
        return next(
            (
                client
                for client in [clients.get(last_called), *clients.values()]
                if client
                and client.hass
                and client.enabled
                and client.available
                and client.device_family != "WHA"
            ),
            None,
        )

    async def async_press(self) -> None:
        """Run the routine."""
        if (client := self._pick_echo()) is None:
            raise HomeAssistantError(f"No Echo is available to run {self.name}")
        client.check_login_changes()
        try:
            await self._run(client)
        except AlexapyLoginError as ex:
            report_relogin_required(self.hass, client._login, client._login.email)
            raise HomeAssistantError(f"Unable to run {self.name}: {ex}") from ex
        except (
            AlexapyConnectionError,
            AlexapyTooManyRequestsError,
            ClientError,
            TimeoutError,
        ) as ex:
            raise HomeAssistantError(f"Unable to run {self.name}: {ex}") from ex

    async def _run(self, client) -> None:
        """Run the routine on client."""
        async with asyncio.timeout(ROUTINES_TIMEOUT):
            automations = await AlexaAPI.get_automations(client._login)
        if automations is None:
            raise HomeAssistantError("Unable to fetch Alexa routines")
        automations = [
            automation for automation in automations if isinstance(automation, dict)
        ]
        automation = next(
            (
                automation
                for automation in automations
                if automation.get("automationId") == self._automation_id
            ),
            {},
        )
        if _enabled_routine_name(automation) is None:
            raise HomeAssistantError(f"{self.name} is not an enabled Alexa routine")
        # Run the validated routine itself: alexapy's run_routine would fetch the
        # routines again and run whichever one matches the name first
        sequence = automation.get("sequence")
        start_node = sequence.get("startNode") if isinstance(sequence, dict) else None
        # A single-action start node has no nodesToExecute; a present one must
        # be a non-empty list
        nodes = start_node.get("nodesToExecute") if isinstance(start_node, dict) else []
        if not (
            isinstance(start_node, dict)
            and start_node
            and (
                "nodesToExecute" not in start_node
                or (isinstance(nodes, list) and nodes)
            )
        ):
            raise HomeAssistantError(f"{self.name} has no actions to run")
        start_node = _populate_current_device(deepcopy(start_node), client)
        nodes = start_node.get("nodesToExecute")
        queue_delay = self._account_dict["options"].get(
            CONF_QUEUE_DELAY, DEFAULT_QUEUE_DELAY
        )
        # Cancelling during queue_delay would leave the routine in alexapy's queue
        await asyncio.shield(
            client.alexa_api.run_behavior(
                nodes if isinstance(nodes, list) else start_node,
                queue_delay=queue_delay,
            )
        )


def _populate_current_device(node, client):
    """Replace the ALEXA_CURRENT_* placeholders like alexapy's run_routine."""
    if isinstance(node, list):
        for item in node:
            _populate_current_device(item, client)
    elif isinstance(node, dict):
        if node.get("deviceType") == "ALEXA_CURRENT_DEVICE_TYPE":
            node["deviceType"] = client._device_type
        if node.get("deviceSerialNumber") == "ALEXA_CURRENT_DSN":
            node["deviceSerialNumber"] = client.device_serial_number
        if node.get("locale") == "ALEXA_CURRENT_LOCALE":
            node["locale"] = client._locale or DEFAULT_LOCALE
        for value in node.values():
            _populate_current_device(value, client)
    return node
