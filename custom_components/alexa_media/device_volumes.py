"""Read the speaker volume of every Echo in one request.

The now-playing state (np/player) usually has no volume for an idle Echo, so
after a restart or reload an idle Echo reports no volume until it plays or its
volume changes. Amazon's allDeviceVolumes endpoint returns the speaker volume
of every device, playing or not; alexa-remote2 reads it as getAllDeviceVolumes.
"""

import logging

from aiohttp import ClientError
from alexapy import AlexaAPI, hide_serial

_LOGGER = logging.getLogger(__name__)

ALL_DEVICE_VOLUMES_PATH = "/api/devices/deviceType/dsn/audio/v1/allDeviceVolumes"


async def get_device_volumes(login) -> dict[str, int | float] | None:
    """Return {serial: speaker volume 0..100}, or None on failure.

    None means the read failed and callers should keep the volumes they have.
    Entries that are malformed or carry an error are skipped, so one bad device
    does not hide the others.
    """
    try:
        response = await AlexaAPI._static_request(  # pylint: disable=protected-access
            "get", login, ALL_DEVICE_VOLUMES_PATH
        )
    except (ClientError, TimeoutError) as err:
        _LOGGER.debug("Reading device volumes failed: %s", err)
        return None
    except Exception:  # pylint: disable=broad-except
        # This read is optional; never let it fail the account refresh
        _LOGGER.debug("Reading device volumes failed unexpectedly", exc_info=True)
        return None
    if response is None:
        _LOGGER.debug("Reading device volumes returned no response")
        return None
    if not 200 <= response.status < 300:
        _LOGGER.debug("Reading device volumes returned HTTP %s", response.status)
        return None
    try:
        body = await response.json(content_type=None)
    except (ValueError, ClientError, TimeoutError) as err:
        _LOGGER.debug("Reading device volumes returned invalid JSON: %s", err)
        return None
    volumes = body.get("volumes") if isinstance(body, dict) else None
    if not isinstance(volumes, list):
        _LOGGER.debug("Reading device volumes returned an unexpected payload")
        return None
    result: dict[str, int | float] = {}
    for entry in volumes:
        if not isinstance(entry, dict) or entry.get("error"):
            continue
        serial = entry.get("dsn")
        volume = entry.get("speakerVolume")
        if (
            not isinstance(serial, str)
            or not serial
            or isinstance(volume, bool)
            or not isinstance(volume, (int, float))
            or not 0 <= volume <= 100
        ):
            continue
        result[serial] = volume
        _LOGGER.debug("%s: speaker volume %s", hide_serial(serial), volume)
    return result
