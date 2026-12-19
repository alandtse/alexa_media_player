"""Tests for the smart-home group and device services."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy import AlexaAPI, AlexapyLoginError
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyError,
    AlexapyTooManyRequestsError,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
import pytest
from runtime_test_helpers import install_account
import voluptuous as vol

from custom_components import alexa_media
from custom_components.alexa_media.const import DATA_ALEXAMEDIA, DOMAIN
from custom_components.alexa_media.helpers import get_account
from custom_components.alexa_media.services import (
    CREATE_SMART_HOME_GROUP_SCHEMA,
    SET_SMART_HOME_DEVICE_ENABLED_SCHEMA,
    SET_SMART_HOME_GROUP_MEMBERS_SCHEMA,
    AlexaMediaServices,
)

EMAIL = "test@example.com"
OTHER_EMAIL = "other@example.com"
GROUP_ID = "amzn1.HomeAutomation.ApplianceGroup.CUSTOMER.GROUP"
ENDPOINT_ID = "amzn1.alexa.endpoint.LAMP"
APPLIANCE_ID = "AAA_SonarCloudService_LAMP"
ECHO_SERIAL = "G0ECHOSERIAL"
ECHO_TYPE = "A32DOYMUN6DTXA"

GROUPS = [
    {
        "groupId": GROUP_ID,
        "name": "Office",
        "type": "SPACE",
        "applianceIds": [APPLIANCE_ID, None],
        "defaults": [],
        # Echo devices assigned to the room are listed here, not in applianceIds.
        "dmsEndpoints": [
            {
                "__type": "AmazonBridgeIdentity",
                "deviceType": ECHO_TYPE,
                "deviceSerialNumber": ECHO_SERIAL,
            }
        ],
    },
    {"groupId": "amzn1.HomeAutomation.ApplianceGroup.CUSTOMER.EMPTY", "name": "attic"},
    {"name": "No ID"},
    "not a group",
]
ENDPOINTS = [
    {
        "id": ENDPOINT_ID,
        "legacyAppliance": {"applianceId": APPLIANCE_ID, "friendlyName": "Lamp"},
    },
    # Renamed in the Alexa app: only the endpoint has the current name.
    {
        "id": "amzn1.alexa.endpoint.LOCK",
        "friendlyName": "Front door",
        "legacyAppliance": {"applianceId": "SKILL_LOCK", "friendlyName": "Door lock"},
    },
    {"id": "amzn1.alexa.endpoint.ECHO", "legacyAppliance": None},
    # The legacy query has no endpoint id.
    {"legacyAppliance": {"applianceId": "SKILL_PLUG", "friendlyName": "Desk plug"}},
    {"legacyAppliance": {"friendlyName": "Nothing to address"}},
    "not an endpoint",
]

# service, data, AlexaAPI method, expected arguments after the login
CHANGES = [
    (
        "rename_smart_home_group",
        {"group_id": GROUP_ID, "name": "Study"},
        "rename_appliance_group",
        (GROUP_ID, "Study"),
    ),
    (
        "set_smart_home_group_members",
        {"group_id": GROUP_ID, "appliance_ids": [APPLIANCE_ID]},
        "set_appliance_group_members",
        (GROUP_ID, [APPLIANCE_ID]),
    ),
    (
        "delete_smart_home_group",
        {"group_id": GROUP_ID},
        "delete_appliance_group",
        (GROUP_ID,),
    ),
    (
        "rename_smart_home_device",
        {"endpoint_id": ENDPOINT_ID, "name": "Desk lamp"},
        "set_endpoint_friendly_name",
        (ENDPOINT_ID, "Desk lamp"),
    ),
    (
        "set_smart_home_device_enabled",
        {"endpoint_id": ENDPOINT_ID, "enabled": False},
        "set_endpoint_enabled",
        (ENDPOINT_ID, False),
    ),
    (
        "forget_smart_home_device",
        {"endpoint_id": ENDPOINT_ID},
        "forget_endpoint",
        (ENDPOINT_ID,),
    ),
    ("discover_smart_home_devices", {}, "discover_appliances", ()),
]
DATA = {
    "get_smart_home_groups": {},
    "create_smart_home_group": {"name": "Office"},
    **{service: data for service, data, *_ in CHANGES},
}
SERVICES = list(DATA)


def _account(state=ConfigEntryState.LOADED, email=EMAIL):
    return {
        "config_entry": MagicMock(state=state),
        "login_obj": MagicMock(email=email),
    }


@pytest.fixture
def accounts(hass):
    """Provide one loaded account and register the services."""
    account = _account()
    install_account(hass, EMAIL, account)
    return {EMAIL: account}


@pytest.fixture
def amazon():
    """Patch AlexaAPI with the signatures of the installed alexapy."""
    with patch("custom_components.alexa_media.services.AlexaAPI", autospec=True) as api:
        api.get_appliance_groups.return_value = GROUPS
        api.get_devices_gql.return_value = ENDPOINTS
        api.create_appliance_group.return_value = {
            "groupId": GROUP_ID,
            "name": "Office",
            "applianceIds": [APPLIANCE_ID],
        }
        for _service, _data, method, _args in CHANGES:
            getattr(api, method).return_value = True
        yield api


@pytest.fixture
async def call(hass, accounts):
    """Return a helper that calls a registered smart-home service."""
    await AlexaMediaServices(hass).register()

    async def _call(service, data=None, *, context=None, response=None):
        if response is None:
            response = service in ("get_smart_home_groups", "create_smart_home_group")
        return await hass.services.async_call(
            DOMAIN,
            service,
            data or {},
            blocking=True,
            context=context,
            return_response=response,
        )

    return _call


async def test_services_are_registered_with_response_support():
    """Only the services that return data declare response support."""
    hass = MagicMock()
    await AlexaMediaServices(hass).register()

    support = {
        call.args[1]: call.kwargs["supports_response"]
        for call in hass.services.async_register.call_args_list
    }
    assert support["get_smart_home_groups"] is SupportsResponse.ONLY
    assert support["create_smart_home_group"] is SupportsResponse.OPTIONAL
    assert support["list_alarms"] is SupportsResponse.ONLY
    for service, *_ in CHANGES:
        assert support[service] is SupportsResponse.NONE


async def test_get_smart_home_groups_maps_groups_to_devices(call, amazon, accounts):
    """The response lists groups and devices with IDs and current names."""
    login = accounts[EMAIL]["login_obj"]

    response = await call("get_smart_home_groups")

    amazon.get_appliance_groups.assert_awaited_once_with(login)
    amazon.get_devices_gql.assert_awaited_once_with(login)
    assert response == {
        "groups": [
            {
                "id": "amzn1.HomeAutomation.ApplianceGroup.CUSTOMER.EMPTY",
                "name": "attic",
                "appliance_ids": [],
                "echo_devices": [],
            },
            {
                "id": GROUP_ID,
                "name": "Office",
                "appliance_ids": [APPLIANCE_ID],
                "echo_devices": [
                    {"serial_number": ECHO_SERIAL, "device_type": ECHO_TYPE}
                ],
            },
        ],
        "devices": [
            {
                "endpoint_id": "amzn1.alexa.endpoint.ECHO",
                "appliance_id": None,
                "name": None,
            },
            {"endpoint_id": None, "appliance_id": "SKILL_PLUG", "name": "Desk plug"},
            {
                "endpoint_id": "amzn1.alexa.endpoint.LOCK",
                "appliance_id": "SKILL_LOCK",
                "name": "Front door",
            },
            {"endpoint_id": ENDPOINT_ID, "appliance_id": APPLIANCE_ID, "name": "Lamp"},
        ],
    }


@pytest.mark.parametrize(
    ("groups", "endpoints"),
    [(None, ENDPOINTS), (GROUPS, None), ({"groups": []}, ENDPOINTS), (GROUPS, "")],
)
async def test_get_smart_home_groups_rejects_missing_or_broken_data(
    call, amazon, groups, endpoints
):
    """A failed or malformed read is an error, not an empty account."""
    amazon.get_appliance_groups.return_value = groups
    amazon.get_devices_gql.return_value = endpoints

    with pytest.raises(HomeAssistantError, match="did not return"):
        await call("get_smart_home_groups")


async def test_create_smart_home_group_returns_new_group(call, amazon, accounts):
    """The new group comes back with the ID the other services take."""
    response = await call(
        "create_smart_home_group",
        {"name": " Office ", "appliance_ids": APPLIANCE_ID},
    )

    amazon.create_appliance_group.assert_awaited_once_with(
        accounts[EMAIL]["login_obj"], "Office", [APPLIANCE_ID]
    )
    assert response == {
        "id": GROUP_ID,
        "name": "Office",
        "appliance_ids": [APPLIANCE_ID],
        "echo_devices": [],
    }


async def test_create_smart_home_group_works_without_response(call, amazon, accounts):
    """Automations can create an empty group without asking for the response."""
    assert (
        await call("create_smart_home_group", {"name": "Office"}, response=False)
        is None
    )

    amazon.create_appliance_group.assert_awaited_once_with(
        accounts[EMAIL]["login_obj"], "Office", []
    )


@pytest.mark.parametrize("group", [None, {}, {"name": "Office"}, ["Office"]])
async def test_create_smart_home_group_unconfirmed(call, amazon, group):
    """An unconfirmed group warns against a retry that could duplicate it."""
    amazon.create_appliance_group.return_value = group

    with pytest.raises(HomeAssistantError, match="check get_smart_home_groups"):
        await call("create_smart_home_group", {"name": "Office"})


@pytest.mark.parametrize(
    "error",
    [AlexapyConnectionError, AlexapyTooManyRequestsError, TimeoutError, AlexapyError],
)
async def test_create_smart_home_group_error_warns_against_retry(call, amazon, error):
    """A transport error during creation may hide a created group."""
    amazon.create_appliance_group.side_effect = error

    with pytest.raises(HomeAssistantError, match="check get_smart_home_groups"):
        await call("create_smart_home_group", {"name": "Office"})


async def test_create_smart_home_group_expired_login_does_not_warn(call, amazon):
    """An expired login stops the request before Alexa, so no group can exist."""
    amazon.create_appliance_group.side_effect = AlexapyLoginError

    with (
        patch("custom_components.alexa_media.services.report_relogin_required"),
        pytest.raises(HomeAssistantError, match="reauthenticate") as raised,
    ):
        await call("create_smart_home_group", {"name": "Office"})
    assert "check get_smart_home_groups" not in str(raised.value)


async def test_changes_to_one_group_do_not_overlap(call, amazon):
    """A rename and a member change of the same group run one after the other."""
    running = 0
    overlaps = []

    async def _change(*_args):
        nonlocal running
        running += 1
        overlaps.append(running)
        await asyncio.sleep(0.01)
        running -= 1
        return True

    amazon.rename_appliance_group.side_effect = _change
    amazon.set_appliance_group_members.side_effect = _change

    await asyncio.gather(
        call("rename_smart_home_group", {"group_id": GROUP_ID, "name": "Office"}),
        call(
            "set_smart_home_group_members",
            {"group_id": GROUP_ID, "appliance_ids": [APPLIANCE_ID]},
        ),
    )

    assert overlaps == [1, 1]


async def test_creations_on_one_account_do_not_overlap(call, amazon):
    """Two creations run one after the other, so each finds its own new group."""
    running = 0
    overlaps = []

    created = 0

    async def _create(_login, name, appliance_ids):
        nonlocal running, created
        running += 1
        overlaps.append(running)
        await asyncio.sleep(0.01)
        running -= 1
        created += 1
        return {
            "groupId": f"{GROUP_ID}.{created}",
            "name": name,
            "applianceIds": list(appliance_ids),
        }

    amazon.create_appliance_group.side_effect = _create

    first, second = await asyncio.gather(
        call("create_smart_home_group", {"name": "Office", "appliance_ids": ["A1"]}),
        call("create_smart_home_group", {"name": "Office", "appliance_ids": ["A2"]}),
    )

    assert overlaps == [1, 1]
    assert amazon.create_appliance_group.await_count == 2
    # Each caller gets the group its own request created, with its own members.
    assert {first["id"], second["id"]} == {f"{GROUP_ID}.1", f"{GROUP_ID}.2"}
    assert first["appliance_ids"] == ["A1"]
    assert second["appliance_ids"] == ["A2"]


async def test_creation_lock_is_per_account(hass, call, amazon, accounts):
    """A creation on one account does not wait for another account."""
    accounts[OTHER_EMAIL] = _account(email=OTHER_EMAIL)
    install_account(hass, OTHER_EMAIL, accounts[OTHER_EMAIL])
    started = asyncio.Event()
    release = asyncio.Event()

    async def _create(login, name, _appliance_ids):
        if login is accounts[EMAIL]["login_obj"]:
            started.set()
            await release.wait()
        return {"groupId": f"{GROUP_ID}.{name}", "name": name}

    amazon.create_appliance_group.side_effect = _create

    blocked = asyncio.ensure_future(
        call("create_smart_home_group", {"name": "Office", "email": EMAIL})
    )
    await started.wait()
    other = await asyncio.wait_for(
        call("create_smart_home_group", {"name": "Hall", "email": OTHER_EMAIL}),
        timeout=1,
    )
    assert other["name"] == "Hall"
    assert not blocked.done()
    release.set()
    assert (await blocked)["name"] == "Office"


@pytest.mark.parametrize(("service", "data", "method", "args"), CHANGES)
async def test_change_calls_alexa(call, amazon, accounts, service, data, method, args):
    """Each change passes the login and the IDs to AlexaAPI."""
    assert await call(service, data) is None

    getattr(amazon, method).assert_awaited_once_with(
        accounts[EMAIL]["login_obj"], *args
    )


@pytest.mark.parametrize(("service", "data", "method", "args"), CHANGES)
@pytest.mark.parametrize("result", [False, None])
async def test_rejected_change_raises(
    call, amazon, service, data, method, args, result
):
    """A change Alexa did not accept is reported to the caller."""
    getattr(amazon, method).return_value = result

    with pytest.raises(HomeAssistantError, match="Alexa did not") as error:
        await call(service, data)
    assert not isinstance(error.value, ServiceValidationError)
    assert ("get_smart_home_groups" in str(error.value)) is bool(args)


async def test_rename_smart_home_device_rejects_underscore(call, amazon):
    """Names Amazon rejects are refused before a request is sent."""
    with pytest.raises(ServiceValidationError, match="underscore"):
        await call(
            "rename_smart_home_device",
            {"endpoint_id": ENDPOINT_ID, "name": "ha_desk_lamp"},
        )

    amazon.set_endpoint_friendly_name.assert_not_called()


@pytest.mark.parametrize("service", SERVICES)
async def test_email_selects_account(hass, call, amazon, accounts, service):
    """With several accounts, email picks the one the request uses."""
    accounts[OTHER_EMAIL] = _account(email=OTHER_EMAIL)
    install_account(hass, OTHER_EMAIL, accounts[OTHER_EMAIL])
    data = DATA[service]

    await call(service, {**data, "email": OTHER_EMAIL})

    logins = {
        mock_call.args[0]
        for mock_call in amazon.mock_calls
        if mock_call.args and isinstance(mock_call.args[0], MagicMock)
    }
    assert logins == {accounts[OTHER_EMAIL]["login_obj"]}


@pytest.mark.parametrize("service", SERVICES)
async def test_several_accounts_need_email(hass, call, amazon, accounts, service):
    """Without email, a call never guesses between accounts."""
    accounts[OTHER_EMAIL] = _account(email=OTHER_EMAIL)
    install_account(hass, OTHER_EMAIL, accounts[OTHER_EMAIL])
    data = DATA[service]

    with pytest.raises(ServiceValidationError, match="set email"):
        await call(service, data)
    assert amazon.mock_calls == []


@pytest.mark.parametrize("email", ["", "  "], ids=["empty", "blank"])
@pytest.mark.parametrize("service", SERVICES)
async def test_empty_email_is_rejected(call, amazon, accounts, service, email):
    """An empty email never falls back to the only loaded account."""
    with pytest.raises(ServiceValidationError, match="email is empty"):
        await call(service, {**DATA[service], "email": email})
    assert amazon.mock_calls == []


@pytest.mark.parametrize(
    "email", [OTHER_EMAIL, "unknown@example.com"], ids=["not_loaded", "unknown"]
)
async def test_unavailable_account_is_rejected(hass, call, amazon, accounts, email):
    """An account that is unknown or not loaded is an invalid target."""
    if email == OTHER_EMAIL:
        accounts[OTHER_EMAIL] = _account(ConfigEntryState.SETUP_RETRY, OTHER_EMAIL)
        installed = install_account(hass, OTHER_EMAIL, accounts[OTHER_EMAIL])
        # The retrying account is in the runtime registry, not a phantom fixture.
        assert get_account(hass, OTHER_EMAIL) is installed

    with pytest.raises(ServiceValidationError, match=email):
        await call("discover_smart_home_devices", {"email": email})
    assert amazon.mock_calls == []


async def test_no_loaded_account_is_rejected(hass, call, amazon, accounts):
    """The services explain when no account can be used."""
    accounts[EMAIL] = _account(ConfigEntryState.SETUP_RETRY)
    install_account(hass, EMAIL, accounts[EMAIL])

    with pytest.raises(ServiceValidationError, match="No eligible"):
        await call("get_smart_home_groups")
    assert amazon.mock_calls == []


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize("caller", ["admin", "user", "unknown", "userless"])
async def test_only_admins_change_the_account(hass, call, amazon, service, caller):
    """Non-admin users cannot read or change the Alexa account."""
    data = DATA[service]
    context = Context(user_id=None if caller == "userless" else "caller")
    user = None if caller == "unknown" else MagicMock(is_admin=caller == "admin")

    with patch.object(hass.auth, "async_get_user", return_value=user):
        if caller in ("admin", "userless"):
            await call(service, data, context=context)
            assert amazon.mock_calls
        else:
            with pytest.raises(Unauthorized if user else UnknownUser) as error:
                await call(service, data, context=context)
            assert error.value.context is context
            assert amazon.mock_calls == []


@pytest.mark.parametrize(
    "service", ["rename_smart_home_group", "set_smart_home_group_members"]
)
async def test_rejected_group_change_adds_no_lock(hass, accounts, amazon, service):
    """A non-admin call is rejected before a lock is created for its group ID."""
    services = AlexaMediaServices(hass)
    await services.register()
    context = Context(user_id="caller")

    with (
        patch.object(
            hass.auth, "async_get_user", return_value=MagicMock(is_admin=False)
        ),
        pytest.raises(Unauthorized),
    ):
        await hass.services.async_call(
            DOMAIN, service, DATA[service], blocking=True, context=context
        )
    assert services._smart_home_group_locks == {}
    assert amazon.mock_calls == []


def test_every_service_has_an_english_translation():
    """The services in strings.json and translations/en.json stay in sync."""
    root = Path(alexa_media.__file__).parent
    strings = json.loads((root / "strings.json").read_text(encoding="utf-8"))
    english = json.loads(
        (root / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert english["services"] == strings["services"]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (AlexapyConnectionError, "did not respond"),
        (AlexapyTooManyRequestsError, "did not respond"),
        (TimeoutError, "did not respond"),
        (AlexapyError, "returned an error"),
        (AlexapyLoginError, "reauthenticate"),
    ],
)
@pytest.mark.parametrize("service", SERVICES)
async def test_alexa_errors_are_reported(
    hass, call, amazon, accounts, service, error, message
):
    """Transport and login errors fail the call; login errors ask for relogin."""
    data = DATA[service]
    for method in (
        "get_appliance_groups",
        "create_appliance_group",
        *(method for _s, _d, method, _a in CHANGES),
    ):
        getattr(amazon, method).side_effect = error

    with (
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(HomeAssistantError, match=message) as raised,
    ):
        await call(service, data)

    assert not isinstance(raised.value, ServiceValidationError)
    assert EMAIL not in str(raised.value)
    if error is AlexapyLoginError:
        relogin.assert_called_once_with(hass, accounts[EMAIL]["login_obj"], EMAIL)
    else:
        relogin.assert_not_called()


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (CREATE_SMART_HOME_GROUP_SCHEMA, {"name": "  "}),
        (CREATE_SMART_HOME_GROUP_SCHEMA, {"name": "Office", "appliance_ids": [""]}),
        (SET_SMART_HOME_GROUP_MEMBERS_SCHEMA, {"group_id": GROUP_ID}),
        (SET_SMART_HOME_DEVICE_ENABLED_SCHEMA, {"endpoint_id": ENDPOINT_ID}),
        (
            SET_SMART_HOME_DEVICE_ENABLED_SCHEMA,
            {"endpoint_id": " ", "enabled": True},
        ),
    ],
)
def test_schemas_reject_invalid_input(schema, data):
    """Empty names and IDs and missing values never reach Alexa."""
    with pytest.raises(vol.Invalid):
        schema(data)


def test_schemas_normalize_input():
    """Single IDs become lists, members can be emptied and booleans are coerced."""
    assert SET_SMART_HOME_GROUP_MEMBERS_SCHEMA(
        {"group_id": GROUP_ID, "appliance_ids": None}
    ) == {"group_id": GROUP_ID, "appliance_ids": []}
    assert SET_SMART_HOME_DEVICE_ENABLED_SCHEMA(
        {"endpoint_id": ENDPOINT_ID, "enabled": "off"}
    ) == {"endpoint_id": ENDPOINT_ID, "enabled": False}


async def test_member_change_keeps_the_echo_devices_of_the_room(call, amazon):
    """The documented read-modify-write flow does not touch Echo assignments.

    Alexa keeps the Echo devices of a room in dmsEndpoints, not in applianceIds,
    and the member change writes applianceIds only.
    """
    read = await call("get_smart_home_groups")
    office = next(group for group in read["groups"] if group["id"] == GROUP_ID)
    assert office["echo_devices"] == [
        {"serial_number": ECHO_SERIAL, "device_type": ECHO_TYPE}
    ]

    await call(
        "set_smart_home_group_members",
        {"group_id": GROUP_ID, "appliance_ids": [*office["appliance_ids"], "NEW"]},
    )

    amazon.set_appliance_group_members.assert_awaited_once()
    _login, group_id, appliance_ids = amazon.set_appliance_group_members.await_args.args
    assert group_id == GROUP_ID
    assert appliance_ids == [APPLIANCE_ID, "NEW"]


async def test_member_change_keeps_members_it_cannot_list(call, accounts):
    """A member stored in another form stays in the group AlexaPy writes."""
    echo = {"dsn": ECHO_SERIAL, "deviceType": ECHO_TYPE}
    group = {
        "groupId": GROUP_ID,
        "name": "Office",
        "applianceIds": [APPLIANCE_ID, echo],
    }
    with (
        patch.object(AlexaAPI, "get_appliance_groups", AsyncMock(return_value=[group])),
        patch.object(AlexaAPI, "_static_request", AsyncMock()) as request,
    ):
        await call(
            "set_smart_home_group_members",
            {"group_id": GROUP_ID, "appliance_ids": ["NEW"]},
        )

    request.assert_awaited_once()
    assert request.await_args.args[0] == "put"
    assert request.await_args.kwargs["data"] == {**group, "applianceIds": ["NEW", echo]}


@pytest.mark.parametrize(
    "groups",
    [
        None,
        [],
        [{"groupId": GROUP_ID, "name": "Office", "applianceIds": {"dsn": "X"}}],
    ],
    ids=["unreadable", "missing", "malformed"],
)
async def test_member_change_writes_nothing_without_a_valid_group(
    call, accounts, groups
):
    """Without a group to change, no PUT is sent and the call fails."""
    with (
        patch.object(AlexaAPI, "get_appliance_groups", AsyncMock(return_value=groups)),
        patch.object(AlexaAPI, "_static_request", AsyncMock()) as request,
        pytest.raises(HomeAssistantError, match="check the IDs"),
    ):
        await call(
            "set_smart_home_group_members",
            {"group_id": GROUP_ID, "appliance_ids": [APPLIANCE_ID]},
        )

    request.assert_not_awaited()


@pytest.mark.parametrize(
    ("service", "data"),
    [
        (
            "set_smart_home_group_members",
            {"group_id": GROUP_ID, "appliance_ids": [APPLIANCE_ID]},
        ),
        ("rename_smart_home_group", {"group_id": GROUP_ID, "name": "Study"}),
        ("create_smart_home_group", {"name": "Study"}),
    ],
)
async def test_malformed_group_entry_is_reported(call, accounts, service, data):
    """A null entry in the group list fails the call and nothing is written."""
    with (
        patch.object(
            AlexaAPI, "get_appliance_groups", AsyncMock(return_value=[None, *GROUPS])
        ),
        patch.object(AlexaAPI, "_static_request", AsyncMock()) as request,
        pytest.raises(HomeAssistantError, match="unexpected response"),
    ):
        await call(service, data)

    request.assert_not_awaited()


async def test_malformed_group_entry_after_create_warns_against_retry(call, accounts):
    """The group may exist if only the read after the request is malformed."""
    with (
        patch.object(
            AlexaAPI, "get_appliance_groups", AsyncMock(side_effect=[[], [None]])
        ),
        patch.object(AlexaAPI, "_static_request", AsyncMock()) as request,
        pytest.raises(HomeAssistantError, match="may have been created"),
    ):
        await call("create_smart_home_group", {"name": "Study"})

    request.assert_awaited_once()
