"""Confirm empty routine discovery without hiding failed requests.

SPDX-License-Identifier: Apache-2.0
"""

import json
from typing import Any

from alexapy import AlexaAPI, AlexaLogin

_EMPTY_ROUTINES_QUERY = """query {
  automations(input: {filter: {types: [ROUTINE]}, limit: 20, includeSourceCode: true}) {
    items { __typename }
    nextToken
  }
}"""


async def async_get_routines(login: AlexaLogin) -> list[dict[str, Any]] | None:
    """Preserve REST results; independently verify an empty amazon.de response."""
    response = await AlexaAPI._static_request(
        "get", login, "/api/behaviors/v2/automations", query={"limit": 1000}
    )
    if response is None or response.status != 200:
        return None
    body = await response.text()
    if body.strip():
        try:
            routines = json.loads(body)
        except ValueError:
            return None
        return routines if isinstance(routines, list) else None

    # An empty HTTP 200 is not evidence that the account has no routines.
    # This fallback was verified against amazon.de. Keep other regions unchanged.
    if login.url != "amazon.de":
        return None
    confirmation = await AlexaAPI._static_request(
        "post",
        login,
        "/nexus/v1/graphql",
        data={"query": _EMPTY_ROUTINES_QUERY},
        additional_headers={"Accept": "application/json", "Accept-Language": "de-DE"},
    )
    if confirmation is None or confirmation.status != 200:
        return None
    try:
        payload = json.loads(await confirmation.text())
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("errors"):
        return None
    data = payload.get("data")
    result = data.get("automations") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        return None
    # Nonempty or paginated results require full routine discovery, not [].
    if (
        result.get("items") == []
        and "nextToken" in result
        and result["nextToken"] is None
    ):
        return []
    return None
