"""Regression tests for independently confirmed empty routine discovery."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError
from alexapy import AlexapyConnectionError, AlexapyLoginError
from alexapy.errors import AlexapyTooManyRequestsError
import pytest

from custom_components.alexa_media.routines_empty import async_get_routines

HELPER = "custom_components.alexa_media.routines_empty"
EMPTY_CONFIRMATION = {"data": {"automations": {"items": [], "nextToken": None}}}


def _response(body, status=200):
    """Return the relevant fields of a response from the AlexaPy transport."""
    return SimpleNamespace(status=status, text=AsyncMock(return_value=body))


@pytest.fixture
def login():
    """Use the Amazon site where the empty response was observed."""
    return SimpleNamespace(url="amazon.de")


@pytest.fixture
def api_request():
    """Intercept transport requests without contacting Amazon."""
    with patch(f"{HELPER}.AlexaAPI._static_request", new_callable=AsyncMock) as mock:
        yield mock


@pytest.mark.parametrize("routines", [[], [{"automationId": "example"}]])
async def test_valid_rest_list_is_preserved(login, api_request, routines):
    """A valid REST list requires no additional query."""
    api_request.return_value = _response(json.dumps(routines))

    assert await async_get_routines(login) == routines

    api_request.assert_awaited_once_with(
        "get", login, "/api/behaviors/v2/automations", query={"limit": 1000}
    )


@pytest.mark.parametrize("body", ["", " \n\t"])
async def test_empty_rest_requires_independent_confirmation(login, api_request, body):
    """Only an explicitly empty, complete GraphQL result confirms absence."""
    api_request.side_effect = [
        _response(body),
        _response(json.dumps(EMPTY_CONFIRMATION)),
    ]

    assert await async_get_routines(login) == []

    assert api_request.await_count == 2
    query_call = api_request.await_args_list[1]
    assert query_call.args == ("post", login, "/nexus/v1/graphql")
    assert "mutation" not in query_call.kwargs["data"]["query"]
    assert "types: [ROUTINE]" in query_call.kwargs["data"]["query"]
    assert query_call.kwargs["additional_headers"] == {
        "Accept": "application/json",
        "Accept-Language": "de-DE",
    }


@pytest.mark.parametrize(
    "body", ["null", "{}", "false", "1", '"text"', "<html>Login</html>"]
)
async def test_unexpected_rest_payload_remains_failure(login, api_request, body):
    """A malformed or unexpected REST value is not an empty routine list."""
    api_request.return_value = _response(body)

    assert await async_get_routines(login) is None
    assert api_request.await_count == 1


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
async def test_http_failure_is_not_empty_success(login, api_request, status):
    """Unsupported, auth, throttling and server failures remain failures."""
    api_request.return_value = _response("", status)

    assert await async_get_routines(login) is None
    assert api_request.await_count == 1


async def test_missing_rest_response_remains_failure(login, api_request):
    """No response is not evidence that the account has no routines."""
    api_request.return_value = None

    assert await async_get_routines(login) is None
    assert api_request.await_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        {**EMPTY_CONFIRMATION, "errors": [{"message": "Request failed"}]},
        {
            "data": {
                "automations": {"items": [{"__typename": "Routine"}], "nextToken": None}
            }
        },
        {"data": {"automations": {"items": [], "nextToken": "more"}}},
        {"data": {"automations": {"items": []}}},
        {"data": {"automations": {"nextToken": None}}},
        {"data": {"automations": None}},
        {"data": None},
        None,
        [],
    ],
)
async def test_incomplete_or_failed_confirmation_remains_failure(
    login, api_request, payload
):
    """Do not discard nonempty, paginated, incomplete or failed discoveries."""
    api_request.side_effect = [_response(""), _response(json.dumps(payload))]

    assert await async_get_routines(login) is None


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
async def test_confirmation_http_failure_remains_failure(login, api_request, status):
    """A failed confirmation does not turn a previous empty response into success."""
    api_request.side_effect = [_response(""), _response("", status)]

    assert await async_get_routines(login) is None


@pytest.mark.parametrize("confirmation", [None, "", "<html>Login</html>"])
async def test_missing_or_malformed_confirmation_remains_failure(
    login, api_request, confirmation
):
    """A missing or non-JSON confirmation remains a failed read."""
    api_request.side_effect = [
        _response(""),
        None if confirmation is None else _response(confirmation),
    ]

    assert await async_get_routines(login) is None


async def test_other_region_does_not_use_confirmation(login, api_request):
    """Do not infer empty discovery on an unverified Amazon site."""
    login.url = "amazon.com"
    api_request.return_value = _response("")

    assert await async_get_routines(login) is None
    assert api_request.await_count == 1


@pytest.mark.parametrize(
    "error",
    [
        AlexapyLoginError,
        AlexapyConnectionError,
        AlexapyTooManyRequestsError,
        ClientError,
    ],
)
@pytest.mark.parametrize("confirming", [False, True])
async def test_transport_exceptions_reach_the_caller(
    login, api_request, error, confirming
):
    """The caller retains responsibility for auth, retry and transport errors."""
    api_request.side_effect = [_response(""), error()] if confirming else error()

    with pytest.raises(error):
        await async_get_routines(login)


async def test_successful_read_after_failure_recovers(login, api_request):
    """A transient server failure does not poison later discovery."""
    routines = [{"automationId": "example"}]
    api_request.side_effect = [_response("", 503), _response(json.dumps(routines))]

    assert await async_get_routines(login) is None
    assert await async_get_routines(login) == routines
