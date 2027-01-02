"""Tests for the services that create, rename, archive and delete Alexa lists."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError
from alexapy import AlexapyLoginError
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyError,
    AlexapyTooManyRequestsError,
)
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er
import pytest
from runtime_test_helpers import install_account
import voluptuous as vol

from custom_components.alexa_media.const import DOMAIN
from custom_components.alexa_media.services import (
    ARCHIVE_LIST_SCHEMA,
    CREATE_LIST_SCHEMA,
    LIST_SCHEMA,
    RENAME_LIST_SCHEMA,
    AlexaMediaServices,
)
from custom_components.alexa_media.todo import ACCOUNT_KEY

EMAIL = "test@example.com"
OTHER_EMAIL = "other@example.com"
CUSTOM = {
    "listId": "custom-1",
    "listType": "CUSTOM",
    "listName": "Hardware store",
    "listStatus": "ACTIVE",
    "version": 4,
}
ARCHIVED = {
    "listId": "old-1",
    "listType": "CUSTOM",
    "listName": "Old",
    "listStatus": "ARCHIVED",
    "version": 9,
}
SHOP = {"listId": "shop-1", "listType": "SHOP", "version": 3}
LISTS = [SHOP, CUSTOM, ARCHIVED, {"listType": "CUSTOM"}, "not a list"]
RECORDS = {record["listId"]: record for record in (SHOP, CUSTOM, ARCHIVED)}

# service, data, AlexaAPI method, arguments after the login
CHANGES = [
    (
        "rename_list",
        {"list_id": "custom-1", "name": "Garden"},
        "update_list",
        ("custom-1", 4),
        {"name": "Garden", "archived": None},
    ),
    (
        "archive_list",
        {"list_id": "custom-1"},
        "update_list",
        ("custom-1", 4),
        {"name": None, "archived": True},
    ),
    (
        "archive_list",
        {"list_id": "old-1", "archived": False},
        "update_list",
        ("old-1", 9),
        {"name": None, "archived": False},
    ),
    ("delete_list", {"list_id": "custom-1"}, "delete_list", ("custom-1", 4), {}),
]
DATA = {
    "get_lists": {},
    "create_list": {"name": "Garden"},
    "rename_list": {"list_id": "custom-1", "name": "Garden"},
    "archive_list": {"list_id": "custom-1"},
    "delete_list": {"list_id": "custom-1"},
}
SERVICES = list(DATA)
RESPONSE_SERVICES = ("get_lists", "create_list")


def _coordinator():
    return MagicMock(
        unsupported=False,
        async_refresh=AsyncMock(),
        async_report_login_error=AsyncMock(),
    )


@pytest.fixture
def accounts(hass):
    """Provide one loaded account with a list coordinator."""
    account = {
        "login_obj": MagicMock(email=EMAIL, url="amazon.com"),
        ACCOUNT_KEY: _coordinator(),
    }
    runtime = install_account(hass, EMAIL, account)
    return {EMAIL: runtime}


@pytest.fixture
def amazon():
    """Patch AlexaAPI with the signatures of the installed alexapy."""
    with patch("custom_components.alexa_media.services.AlexaAPI", autospec=True) as api:
        api.get_lists.return_value = LISTS
        api.get_list.side_effect = lambda login, list_id: (
            {"listInfo": dict(RECORDS[list_id])} if list_id in RECORDS else None
        )
        api.create_list.return_value = {
            "listInfo": {"listId": "new-1", "listName": "Garden", "version": 1}
        }
        api.update_list.return_value = {"listInfo": {"listId": "custom-1"}}
        api.delete_list.return_value = True
        yield api


@pytest.fixture
async def call(hass, accounts):
    """Return a helper that calls a registered list service."""
    await AlexaMediaServices(hass).register()

    async def _call(service, data=None, *, context=None, response=None):
        if response is None:
            response = service in RESPONSE_SERVICES
        return await hass.services.async_call(
            DOMAIN,
            service,
            data or {},
            blocking=True,
            context=context,
            return_response=response,
        )

    return _call


def _register_list_entity(hass, accounts, list_id, email=EMAIL):
    entry = accounts[email].config_entry
    return (
        er.async_get(hass)
        .async_get_or_create(
            "todo",
            DOMAIN,
            f"{entry.entry_id}_list_{list_id}",
            config_entry=entry,
        )
        .entity_id
    )


async def test_list_services_are_registered_with_response_support():
    """get_lists answers only with data; create_list may answer."""
    hass = MagicMock()
    await AlexaMediaServices(hass).register()

    support = {
        call.args[1]: call.kwargs["supports_response"]
        for call in hass.services.async_register.call_args_list
    }
    assert support["get_lists"] is SupportsResponse.ONLY
    assert support["create_list"] is SupportsResponse.OPTIONAL
    for service in ("rename_list", "archive_list", "delete_list"):
        assert support[service] is SupportsResponse.NONE


async def test_get_lists_returns_archived_lists_and_entities(
    hass, call, amazon, accounts
):
    """Archived lists are listed too; lists with an entity name it."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")

    response = await call("get_lists")

    amazon.get_lists.assert_awaited_once_with(accounts[EMAIL]["login_obj"])
    assert response == {
        "lists": [
            {
                "list_id": "shop-1",
                "name": None,
                "type": "SHOP",
                "archived": False,
                "entity_id": None,
            },
            {
                "list_id": "custom-1",
                "name": "Hardware store",
                "type": "CUSTOM",
                "archived": False,
                "entity_id": entity_id,
            },
            {
                "list_id": "old-1",
                "name": "Old",
                "type": "CUSTOM",
                "archived": True,
                "entity_id": None,
            },
        ]
    }


@pytest.mark.parametrize("records", [None, {"listInfoList": []}])
async def test_get_lists_rejects_missing_data(call, amazon, records):
    """A read without a list of lists fails instead of returning nothing."""
    amazon.get_lists.return_value = records

    with pytest.raises(HomeAssistantError, match="did not return the lists"):
        await call("get_lists")


async def test_create_list_returns_the_new_list_and_reads_the_lists(
    call, amazon, accounts
):
    """The new list's ID comes back and the to-do entities are read again."""
    response = await call("create_list", {"name": "Garden"})

    amazon.create_list.assert_awaited_once_with(accounts[EMAIL]["login_obj"], "Garden")
    assert response == {"list_id": "new-1", "name": "Garden"}
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_awaited_once()


async def test_create_list_works_without_response(call, amazon):
    """An automation can create a list without asking for the response."""
    assert await call("create_list", {"name": "Garden"}, response=False) is None
    amazon.create_list.assert_awaited_once()


@pytest.mark.parametrize("envelope", [None, {}, {"listInfo": {"listName": "x"}}])
async def test_create_list_unconfirmed(call, amazon, accounts, envelope):
    """An unconfirmed creation warns against a blind retry."""
    amazon.create_list.return_value = envelope

    with pytest.raises(HomeAssistantError, match="check get_lists before trying"):
        await call("create_list", {"name": "Garden"})
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [AlexapyConnectionError, AlexapyError, TimeoutError, ClientError]
)
async def test_create_list_error_warns_against_retry(call, amazon, error):
    """The list may exist after a failed request, so the error says so."""
    amazon.create_list.side_effect = error

    with pytest.raises(HomeAssistantError, match="may have been created"):
        await call("create_list", {"name": "Garden"})


async def test_create_list_refused_login_does_not_warn(call, amazon):
    """A refused login stops the request before it reaches Alexa."""
    amazon.create_list.side_effect = AlexapyLoginError

    with pytest.raises(HomeAssistantError) as raised:
        await call("create_list", {"name": "Garden"})
    assert "may have been created" not in str(raised.value)


@pytest.mark.parametrize(
    ("service", "data", "method", "args", "kwargs"),
    CHANGES,
    ids=["rename", "archive", "restore", "delete"],
)
async def test_change_uses_the_current_version(
    call, amazon, accounts, service, data, method, args, kwargs
):
    """Each change reads the list first and sends its current version."""
    login = accounts[EMAIL]["login_obj"]

    await call(service, data)

    amazon.get_list.assert_awaited_once_with(login, data["list_id"])
    getattr(amazon, method).assert_awaited_once_with(login, *args, **kwargs)
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_awaited_once()


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("rename_list", {"list_id": "custom-1", "name": "Hardware store"}),
        ("archive_list", {"list_id": "old-1"}),
        ("archive_list", {"list_id": "custom-1", "archived": False}),
    ],
)
async def test_a_change_to_the_current_state_sends_nothing(
    call, amazon, accounts, service, data
):
    """Renaming to the current name or archiving an archived list sends nothing.

    The lists are still read again, so a retry after a change whose answer was
    lost updates the entity.
    """
    await call(service, data)

    amazon.update_list.assert_not_awaited()
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_awaited_once()


@pytest.mark.parametrize("service", ["rename_list", "archive_list", "delete_list"])
async def test_built_in_lists_are_refused(call, amazon, service):
    """The shopping and to-do lists cannot be renamed, archived or deleted."""
    data = {**DATA[service], "list_id": "shop-1"}

    with pytest.raises(ServiceValidationError, match="does not allow"):
        await call(service, data)
    amazon.update_list.assert_not_awaited()
    amazon.delete_list.assert_not_awaited()


@pytest.mark.parametrize("service", ["rename_list", "archive_list", "delete_list"])
async def test_an_unknown_list_is_reported(call, amazon, service):
    """A list Alexa does not return is not changed."""
    data = {**DATA[service], "list_id": "gone"}

    with pytest.raises(HomeAssistantError, match="check the ID with get_lists"):
        await call(service, data)
    amazon.update_list.assert_not_awaited()
    amazon.delete_list.assert_not_awaited()


@pytest.mark.parametrize("version", [None, "", " ", True, 1.5])
@pytest.mark.parametrize("service", ["rename_list", "delete_list"])
async def test_a_list_without_a_version_is_not_changed(call, amazon, service, version):
    """Every change needs the version of the list."""
    amazon.get_list.side_effect = None
    amazon.get_list.return_value = {"listInfo": {**CUSTOM, "version": version}}

    with pytest.raises(HomeAssistantError, match="without a version"):
        await call(service, DATA[service])
    amazon.update_list.assert_not_awaited()
    amazon.delete_list.assert_not_awaited()


@pytest.mark.parametrize(
    ("service", "method", "result"),
    [
        ("rename_list", "update_list", None),
        ("archive_list", "update_list", {}),
        ("delete_list", "delete_list", False),
    ],
)
async def test_a_rejected_change_raises(
    call, amazon, accounts, service, method, result
):
    """A change Alexa rejects, for example for an old version, fails the call."""
    getattr(amazon, method).return_value = result

    with pytest.raises(HomeAssistantError, match="try again"):
        await call(service, DATA[service])
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_not_awaited()


async def test_entity_targets_its_list(hass, call, amazon, accounts):
    """A to-do entity of the integration names its account and list."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")

    await call("rename_list", {"entity_id": entity_id, "name": "Garden"})

    amazon.update_list.assert_awaited_once_with(
        accounts[EMAIL]["login_obj"], "custom-1", 4, name="Garden", archived=None
    )


async def test_entity_of_a_second_account_needs_no_email(hass, call, amazon, accounts):
    """The entity decides the account even when several are loaded."""
    other = install_account(
        hass,
        OTHER_EMAIL,
        {
            "login_obj": MagicMock(email=OTHER_EMAIL, url="amazon.com"),
            ACCOUNT_KEY: _coordinator(),
        },
    )
    accounts[OTHER_EMAIL] = other
    entity_id = _register_list_entity(hass, accounts, "custom-1", OTHER_EMAIL)

    await call("archive_list", {"entity_id": entity_id})

    amazon.update_list.assert_awaited_once_with(
        other["login_obj"], "custom-1", 4, name=None, archived=True
    )
    other[ACCOUNT_KEY].async_refresh.assert_awaited_once()
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_not_awaited()


async def test_entity_and_a_different_email_are_refused(hass, call, amazon, accounts):
    """An email that does not own the entity is a mistake."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")

    with pytest.raises(ServiceValidationError, match="another Alexa account"):
        await call("delete_list", {"entity_id": entity_id, "email": OTHER_EMAIL})
    assert amazon.mock_calls == []


async def test_other_entities_are_refused(hass, call, amazon, accounts):
    """Only the to-do entities of this integration name an Alexa list."""
    registry = er.async_get(hass)
    other_todo = registry.async_get_or_create("todo", "local_todo", "x").entity_id
    media = registry.async_get_or_create(
        "media_player", DOMAIN, "serial", config_entry=accounts[EMAIL].config_entry
    ).entity_id
    stray = registry.async_get_or_create("todo", DOMAIN, "not-a-list").entity_id

    for entity_id in (other_todo, media, stray, "todo.missing"):
        with pytest.raises(ServiceValidationError, match="not an Alexa list"):
            await call("delete_list", {"entity_id": entity_id})
    assert amazon.mock_calls == []


async def test_entity_of_an_unloaded_account_is_refused(hass, call, amazon, accounts):
    """A list entity whose account is not loaded cannot be changed."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    gone = MockConfigEntry(domain=DOMAIN, data={"email": OTHER_EMAIL})
    gone.add_to_hass(hass)
    entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "todo", DOMAIN, f"{gone.entry_id}_list_custom-1", config_entry=gone
        )
        .entity_id
    )

    with pytest.raises(ServiceValidationError, match="is not loaded"):
        await call("delete_list", {"entity_id": entity_id})
    assert amazon.mock_calls == []


def _register_last_read_sensor(hass, accounts, list_id, email=EMAIL):
    entry = accounts[email].config_entry
    return (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_list_{list_id}_last_read",
            config_entry=entry,
        )
        .entity_id
    )


async def test_delete_removes_the_entity_of_the_list(hass, call, amazon, accounts):
    """The to-do entity and the "last read" sensor of a deleted list do not
    stay behind unavailable."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")
    sensor_id = _register_last_read_sensor(hass, accounts, "custom-1")
    kept = _register_list_entity(hass, accounts, "old-1")
    kept_sensor = _register_last_read_sensor(hass, accounts, "old-1")

    await call("delete_list", {"entity_id": entity_id})

    registry = er.async_get(hass)
    assert registry.async_get(entity_id) is None
    assert registry.async_get(sensor_id) is None
    assert registry.async_get(kept) is not None
    assert registry.async_get(kept_sensor) is not None


async def test_a_delete_retry_removes_the_left_entity(hass, call, amazon, accounts):
    """A list already deleted loses its entities once the lists confirm it."""
    entity_id = _register_list_entity(hass, accounts, "gone")
    sensor_id = _register_last_read_sensor(hass, accounts, "gone")

    await call("delete_list", {"entity_id": entity_id})

    assert er.async_get(hass).async_get(entity_id) is None
    assert er.async_get(hass).async_get(sensor_id) is None
    amazon.delete_list.assert_not_awaited()
    accounts[EMAIL][ACCOUNT_KEY].async_refresh.assert_awaited_once()


async def test_overlapping_delete_retries_remove_the_entity_once(
    hass, call, amazon, accounts, monkeypatch
):
    """Two retries that both confirm the list is gone do not both remove it.

    Home Assistant 2025.2, the oldest this integration supports, raises
    KeyError when an entry that is already gone is removed; newer releases
    ignore it. The registry is made to raise as 2025.2 does.
    """
    entity_id = _register_list_entity(hass, accounts, "gone")
    remove = er.EntityRegistry.async_remove

    def strict_remove(registry, entity_id):
        if entity_id not in registry.entities:
            raise KeyError(entity_id)
        remove(registry, entity_id)

    monkeypatch.setattr(er.EntityRegistry, "async_remove", strict_remove)
    read_one = amazon.get_list.side_effect

    async def slow_read_one(*args):
        await asyncio.sleep(0)
        return read_one(*args)

    async def slow_read_all(*args):
        await asyncio.sleep(0)
        return LISTS

    amazon.get_list.side_effect = slow_read_one
    amazon.get_lists.side_effect = slow_read_all

    await asyncio.gather(
        call("delete_list", {"entity_id": entity_id}),
        call("delete_list", {"entity_id": entity_id}),
    )

    assert er.async_get(hass).async_get(entity_id) is None
    amazon.delete_list.assert_not_awaited()


@pytest.mark.parametrize(
    "lists",
    [
        AlexapyConnectionError("down"),
        None,
        [{"listId": "gone", "listName": "Gone", "version": 1}],
    ],
    ids=["read-fails", "no-data", "still-listed"],
)
async def test_a_delete_retry_keeps_the_entity_unless_confirmed(
    hass, call, amazon, accounts, lists
):
    """The entity stays when the lists cannot confirm the list is gone."""
    entity_id = _register_list_entity(hass, accounts, "gone")
    if isinstance(lists, Exception):
        amazon.get_lists.side_effect = lists
    else:
        amazon.get_lists.return_value = lists

    with pytest.raises(HomeAssistantError, match="check the ID with get_lists"):
        await call("delete_list", {"entity_id": entity_id})
    assert er.async_get(hass).async_get(entity_id) is not None


async def test_a_failed_delete_keeps_the_entity(hass, call, amazon, accounts):
    """The entity stays when Alexa did not delete the list."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")
    amazon.delete_list.return_value = False

    with pytest.raises(HomeAssistantError):
        await call("delete_list", {"entity_id": entity_id})
    assert er.async_get(hass).async_get(entity_id) is not None


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"list_id": " "},
        {"list_id": "custom-1", "entity_id": "todo.hardware_store"},
        {"entity_id": "not an entity"},
    ],
)
def test_list_schemas_need_one_target(data):
    """A list change names exactly one list."""
    for schema in (LIST_SCHEMA, RENAME_LIST_SCHEMA, ARCHIVE_LIST_SCHEMA):
        with pytest.raises(vol.Invalid):
            schema({**data, "name": "Garden"} if schema is RENAME_LIST_SCHEMA else data)


def test_list_schemas_normalize_input():
    """Names must not be empty and archiving is the default."""
    with pytest.raises(vol.Invalid):
        CREATE_LIST_SCHEMA({"name": "  "})
    with pytest.raises(vol.Invalid):
        RENAME_LIST_SCHEMA({"list_id": "custom-1", "name": ""})
    assert ARCHIVE_LIST_SCHEMA({"list_id": "custom-1"}) == {
        "list_id": "custom-1",
        "archived": True,
    }
    assert ARCHIVE_LIST_SCHEMA({"list_id": "custom-1", "archived": "off"}) == {
        "list_id": "custom-1",
        "archived": False,
    }


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (AlexapyConnectionError, "did not respond"),
        (AlexapyTooManyRequestsError, "did not respond"),
        (TimeoutError, "did not respond"),
        (ClientError, "did not respond"),
        (AlexapyError, "returned an error"),
        (ValueError, "returned an error"),
        (AlexapyLoginError, "refused the login"),
    ],
)
@pytest.mark.parametrize("service", SERVICES)
async def test_alexa_errors_are_reported(
    call, amazon, accounts, service, error, message
):
    """Errors fail the call; a refused login goes to the list coordinator."""
    for method in ("get_lists", "get_list", "create_list"):
        getattr(amazon, method).side_effect = error

    with pytest.raises(HomeAssistantError, match=message) as raised:
        await call(service, DATA[service])

    assert not isinstance(raised.value, ServiceValidationError)
    assert EMAIL not in str(raised.value)
    coordinator = accounts[EMAIL][ACCOUNT_KEY]
    if error is AlexapyLoginError:
        coordinator.async_report_login_error.assert_awaited_once_with(
            accounts[EMAIL]["login_obj"], None
        )
    else:
        coordinator.async_report_login_error.assert_not_awaited()


@pytest.mark.parametrize(
    "test_loggedin",
    [
        pytest.param(AsyncMock(return_value=False), id="logged_out"),
        pytest.param(AsyncMock(side_effect=TimeoutError), id="test_failed"),
        pytest.param(AsyncMock(return_value=True), id="refresh_failed"),
    ],
)
async def test_refused_login_without_lists_asks_for_relogin(
    hass, call, amazon, accounts, test_loggedin
):
    """Without a list coordinator, a refused login that can't be renewed asks
    for a relogin."""
    accounts[EMAIL].extra.pop(ACCOUNT_KEY)
    login = accounts[EMAIL]["login_obj"]
    login.access_token = "expired"  # nosec B105
    login.expires_in = time.time() - 60
    login.test_loggedin = test_loggedin
    login.refresh_token = "refresh"  # nosec B105
    login._oauth_lock = asyncio.Lock()  # pylint: disable=protected-access
    login.refresh_access_token = AsyncMock(return_value=False)
    amazon.get_lists.side_effect = AlexapyLoginError

    with (
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(HomeAssistantError, match="refused the login"),
    ):
        await call("get_lists")
    relogin.assert_called_once_with(hass, accounts[EMAIL]["login_obj"], EMAIL)


def _renewable_login(accounts, expires_in):
    accounts[EMAIL].extra.pop(ACCOUNT_KEY)
    login = accounts[EMAIL]["login_obj"]
    login.access_token = "old"  # nosec B105
    login.expires_in = expires_in
    login.refresh_token = "refresh"  # nosec B105
    login._oauth_lock = asyncio.Lock()  # pylint: disable=protected-access
    login.test_loggedin = AsyncMock(return_value=True)

    async def _refresh():
        login.access_token = "renewed"  # nosec B105
        login.expires_in = time.time() + 3600
        return True

    login.refresh_access_token = AsyncMock(side_effect=_refresh)
    return login


async def test_expired_token_without_lists_is_renewed_before_the_request(
    hass, call, amazon, accounts
):
    """Without a list coordinator, a token that ran out is renewed first, so
    the request works instead of being refused by AlexaPy."""
    login = _renewable_login(accounts, time.time() - 60)
    seen = []
    amazon.get_lists.side_effect = lambda login_obj: (
        seen.append(login_obj.access_token) or LISTS
    )

    await call("get_lists")

    login.refresh_access_token.assert_awaited_once()
    assert seen == ["renewed"]


async def test_same_token_renewed_before_refused_request(hass, call, amazon, accounts):
    """A successful early renewal must not mask a later refusal."""
    login = _renewable_login(accounts, time.time() - 60)
    login.access_token = "renewed"  # nosec B105
    amazon.get_lists.side_effect = AlexapyLoginError
    with (
        patch("custom_components.alexa_media.services.report_relogin_required"),
        pytest.raises(HomeAssistantError, match="refused the login"),
    ):
        await call("get_lists")
    assert login.refresh_access_token.await_count == 2
    amazon.get_lists.assert_awaited_once()


async def test_refused_token_without_lists_is_renewed_not_relogged(
    hass, call, amazon, accounts
):
    """Without a list coordinator, a token the list API refused is renewed
    instead of asking for a relogin; the request itself is not repeated."""
    login = _renewable_login(accounts, time.time() + 3600)
    amazon.get_lists.side_effect = AlexapyLoginError

    with (
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(HomeAssistantError, match="refused the login"),
    ):
        await call("get_lists")
    login.refresh_access_token.assert_awaited_once()
    relogin.assert_not_called()
    amazon.get_lists.assert_awaited_once()


async def test_a_replaced_login_is_not_reported(hass, call, amazon, accounts):
    """A reauthentication that replaces the login during the renewal is not
    reset by a relogin report for the old login."""
    accounts[EMAIL].extra.pop(ACCOUNT_KEY)
    login = accounts[EMAIL]["login_obj"]
    login.access_token = "refused"  # nosec B105
    login.expires_in = time.time() + 3600

    async def _replaced():
        accounts[EMAIL]["login_obj"] = MagicMock(email=EMAIL, url="amazon.com")
        return False

    login.test_loggedin = AsyncMock(side_effect=_replaced)
    amazon.get_lists.side_effect = AlexapyLoginError

    with (
        patch(
            "custom_components.alexa_media.services.report_relogin_required"
        ) as relogin,
        pytest.raises(HomeAssistantError, match="refused the login"),
    ):
        await call("get_lists")
    relogin.assert_not_called()


async def test_unsupported_marketplace_is_refused(call, amazon, accounts):
    """An Amazon domain without the list API sends no list request."""
    accounts[EMAIL]["login_obj"].url = "amazon.example"

    with pytest.raises(ServiceValidationError, match="not available"):
        await call("get_lists")
    assert amazon.mock_calls == []


async def test_lists_without_a_list_platform_are_not_read_again(call, amazon, accounts):
    """No refresh is requested when the account has no list coordinator."""
    coordinator = accounts[EMAIL][ACCOUNT_KEY]
    coordinator.unsupported = True

    await call("create_list", {"name": "Garden"})
    coordinator.async_refresh.assert_not_awaited()


@pytest.mark.parametrize("service", SERVICES)
async def test_only_admins_change_lists(hass, call, amazon, service):
    """Non-admin users cannot read or change the Alexa lists."""
    context = Context(user_id="caller")
    with (
        patch.object(
            hass.auth, "async_get_user", return_value=MagicMock(is_admin=False)
        ),
        pytest.raises(Unauthorized),
    ):
        await call(service, DATA[service], context=context)
    assert amazon.mock_calls == []


async def test_only_admins_change_lists_by_entity(hass, call, amazon, accounts):
    """The admin check also covers calls that name an entity."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")
    context = Context(user_id="caller")
    with (
        patch.object(
            hass.auth, "async_get_user", return_value=MagicMock(is_admin=False)
        ),
        pytest.raises(Unauthorized),
    ):
        await call("delete_list", {"entity_id": entity_id}, context=context)
    assert amazon.mock_calls == []


async def test_several_accounts_need_email_for_list_ids(hass, call, amazon, accounts):
    """A list ID alone cannot choose between accounts."""
    install_account(
        hass,
        OTHER_EMAIL,
        {"login_obj": MagicMock(email=OTHER_EMAIL, url="amazon.com")},
    )

    with pytest.raises(ServiceValidationError, match="set email"):
        await call("delete_list", {"list_id": "custom-1"})
    amazon.delete_list.assert_not_awaited()


@pytest.mark.parametrize("service", SERVICES)
async def test_lists_turned_off_send_no_request(hass, call, amazon, accounts, service):
    """With the lists option off, no list action reaches Alexa."""
    entry = accounts[EMAIL].config_entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "include_alexa_lists": False}
    )

    with pytest.raises(ServiceValidationError, match="turned off"):
        await call(service, DATA[service])
    assert amazon.mock_calls == []


async def test_delete_follows_an_entity_renamed_during_the_request(
    hass, call, amazon, accounts
):
    """The entity is removed under its new ID, and the entity that took the old
    one is left alone."""
    entity_id = _register_list_entity(hass, accounts, "custom-1")
    registry = er.async_get(hass)
    taken = {}

    def _rename(*args):
        registry.async_update_entity(entity_id, new_entity_id="todo.renamed")
        taken["id"] = registry.async_get_or_create(
            "todo",
            "other",
            "unrelated",
            suggested_object_id=entity_id.split(".", 1)[1],
        ).entity_id
        return True

    amazon.delete_list.side_effect = _rename

    await call("delete_list", {"list_id": "custom-1"})

    assert taken["id"] == entity_id
    assert registry.async_get("todo.renamed") is None
    assert registry.async_get(entity_id) is not None


async def test_a_slower_delete_retry_succeeds_after_the_entity_is_removed(
    hass, call, amazon, accounts
):
    """A retry whose read ends after another one removed the entity still
    confirms that the list is gone."""
    entity_id = _register_list_entity(hass, accounts, "gone")
    registry = er.async_get(hass)

    def _removed_meanwhile(login, list_id):
        registry.async_remove(entity_id)

    amazon.get_list.side_effect = _removed_meanwhile

    await call("delete_list", {"list_id": "gone"})

    amazon.get_lists.assert_awaited_once()


async def test_refused_create_keeps_original_token(call, amazon, accounts):
    """A concurrent renewal must not cause a write to be replayed."""
    login = accounts[EMAIL]["login_obj"]
    login.access_token = "original"  # nosec B105

    async def create(login, name):
        login.access_token = "replacement"  # nosec B105
        raise AlexapyLoginError("401")

    amazon.create_list.side_effect = create
    with pytest.raises(HomeAssistantError, match="refused the login"):
        await call("create_list", {"name": "Garden"})
    amazon.create_list.assert_awaited_once()
    accounts[EMAIL][ACCOUNT_KEY].async_report_login_error.assert_awaited_once_with(
        login, "original"
    )
