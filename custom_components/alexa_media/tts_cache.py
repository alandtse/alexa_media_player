"""Where converted cloud_say audio is cached, and the URL Amazon fetches it from.

Amazon's cloud downloads the audio for an ``<audio src>`` announcement itself,
without Home Assistant credentials. The cache used to live in www/alexa_tts,
which Home Assistant serves at /local/ to anyone, so every announcement stayed
publicly downloadable. It now lives in the local media directory, which is only
served through the authenticated media_source view, and Amazon gets a signed
URL that expires after TTS_SIGNED_URL_TTL.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path

from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .const import (
    CONF_LEGACY_TTS_WWW,
    DEFAULT_LEGACY_TTS_WWW,
    DOMAIN,
    LEGACY_TTS_URL_PATH,
    TTS_CACHE_SUBDIR,
    TTS_SIGNED_URL_TTL,
    UPLOAD_PATH,
)
from .helpers import config_entry_option

_LOGGER = logging.getLogger(__name__)

# Only files this integration writes; anything else in www/alexa_tts is left alone.
_CACHE_FILE_PATTERNS = ("*_input.mp3", "*_partial.mp3", "*_output.mp3")

# Warn about the public fallback once per run, not on every announcement.
_warned_public_fallback = False


@dataclass(frozen=True)
class TtsCacheLocation:
    """A cache directory on disk and the URL path that serves it."""

    directory: Path
    url_path: str
    signed: bool


def _legacy_location(hass: HomeAssistant) -> TtsCacheLocation:
    """Return the public www/alexa_tts location."""
    return TtsCacheLocation(
        directory=Path(hass.config.path(UPLOAD_PATH)),
        url_path=LEGACY_TTS_URL_PATH,
        signed=False,
    )


def _warn_public_fallback(reason: str) -> None:
    """Say once per run that announcements end up in the public folder."""
    global _warned_public_fallback  # pylint: disable=global-statement

    if _warned_public_fallback:
        return
    _warned_public_fallback = True
    _LOGGER.warning(
        "%s, so the Alexa TTS cache is kept in %s, which Home Assistant serves "
        "publicly at %s",
        reason,
        UPLOAD_PATH,
        LEGACY_TTS_URL_PATH,
    )


def tts_cache_location(hass: HomeAssistant, legacy: bool) -> TtsCacheLocation:
    """Return where cloud_say audio should be cached. Run in the executor.

    Falls back to the legacy www/ location only when asked to, or when there is
    no private media directory served by media_source to put the cache in. The
    manifest lists media_source in after_dependencies, so if it is configured at
    all it is set up before this integration.
    """
    if legacy:
        return _legacy_location(hass)
    media_dirs = hass.config.media_dirs
    if "media_source" not in hass.config.components or not media_dirs:
        _warn_public_fallback(
            "No media directory is available (is the media_source integration, "
            "part of default_config, enabled?)"
        )
        return _legacy_location(hass)
    # Anything inside www/ is also served at /local/, so signing wouldn't protect it.
    public_dir = Path(hass.config.path("www")).resolve()
    # "local" first, then the order they are configured in
    for source_dir_id in sorted(media_dirs, key=lambda dir_id: dir_id != "local"):
        directory = Path(media_dirs[source_dir_id]) / TTS_CACHE_SUBDIR
        if not directory.resolve().is_relative_to(public_dir):
            return TtsCacheLocation(
                directory=directory,
                url_path=f"/media/{source_dir_id}/{TTS_CACHE_SUBDIR}",
                signed=True,
            )
    _warn_public_fallback("Every media directory is inside the public www folder")
    return _legacy_location(hass)


async def async_prepare_cache_location(
    hass: HomeAssistant, legacy: bool
) -> TtsCacheLocation:
    """Return a cache location that exists and can be written to.

    If the media directory can't be used, fall back to the legacy location.
    Setup and playback both get their location here, and playback writes to and
    builds the URL from the one it was given, so the two always match. Raises
    OSError only if the legacy location can't be used either.
    """
    location = await hass.async_add_executor_job(tts_cache_location, hass, legacy)
    try:
        await hass.async_add_executor_job(ensure_cache_dir, location)
    except OSError as err:
        if not location.signed:
            raise
        _warn_public_fallback(f"The media directory can't be used ({err})")
        location = _legacy_location(hass)
        await hass.async_add_executor_job(ensure_cache_dir, location)
    return location


def legacy_cache_in_use(hass: HomeAssistant) -> bool:
    """Return whether any enabled account is set to keep using www/alexa_tts.

    The folder is shared by all accounts. Entries that aren't loaded yet count
    too, so the result doesn't depend on the order accounts are set up in.
    """
    return any(
        config_entry_option(entry, CONF_LEGACY_TTS_WWW, DEFAULT_LEGACY_TTS_WWW)
        for entry in hass.config_entries.async_entries(DOMAIN, include_disabled=False)
    )


def tts_audio_url(
    hass: HomeAssistant, public_url: str, location: TtsCacheLocation, file_name: str
) -> str:
    """Return the URL Amazon should fetch a cached file from."""
    path = f"{location.url_path}/{file_name.lstrip('/')}"
    if location.signed:
        path = async_sign_path(hass, path, TTS_SIGNED_URL_TTL, use_content_user=True)
    return f"{public_url.rstrip('/')}{path}"


def ensure_cache_dir(location: TtsCacheLocation) -> None:
    """Create the cache directory and check it is writable. Run in the executor.

    A directory left from an earlier run can exist on a mount that is now
    read-only, so mkdir succeeding is not enough.
    """
    location.directory.mkdir(parents=True, exist_ok=True)
    if not os.access(location.directory, os.W_OK | os.X_OK):
        raise PermissionError(f"{location.directory} is not writable")


def remove_legacy_cache(hass: HomeAssistant) -> None:
    """Delete audio cached in www/alexa_tts by earlier versions. Run in the executor.

    Leaving it there keeps every past announcement publicly downloadable. The
    folder itself is removed only if nothing else is in it.
    """
    legacy_dir = Path(hass.config.path(UPLOAD_PATH))
    if not legacy_dir.is_dir():
        return
    removed = 0
    for pattern in _CACHE_FILE_PATTERNS:
        for cached in legacy_dir.glob(pattern):
            try:
                cached.unlink()
                removed += 1
            except OSError as err:
                _LOGGER.warning("Could not remove %s: %s", cached, err)
    try:
        legacy_dir.rmdir()
    except OSError:
        pass  # Not empty: something else lives there, so leave it.
    if removed:
        _LOGGER.info(
            "Removed %s cached TTS files from %s, which was served publicly",
            removed,
            legacy_dir,
        )
