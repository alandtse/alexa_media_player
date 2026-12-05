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
from pathlib import Path

from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .const import (
    LEGACY_TTS_URL_PATH,
    TTS_CACHE_SUBDIR,
    TTS_SIGNED_URL_TTL,
    UPLOAD_PATH,
)

_LOGGER = logging.getLogger(__name__)

# Only files this integration writes; anything else in www/alexa_tts is left alone.
_CACHE_FILE_PATTERNS = ("*_input.mp3", "*_output.mp3")

# Warn about the public fallback once per run, not on every announcement.
_warned_public_fallback = False


@dataclass(frozen=True)
class TtsCacheLocation:
    """A cache directory on disk and the URL path that serves it."""

    directory: Path
    url_path: str
    signed: bool


def tts_cache_location(hass: HomeAssistant, legacy: bool) -> TtsCacheLocation:
    """Return where cloud_say audio is cached for this account.

    Falls back to the legacy www/ location only when asked to, or when there is
    no media directory served by media_source to put the cache in.
    """
    global _warned_public_fallback  # pylint: disable=global-statement

    if not legacy:
        media_dirs = hass.config.media_dirs
        if "media_source" in hass.config.components and media_dirs:
            source_dir_id = "local" if "local" in media_dirs else next(iter(media_dirs))
            return TtsCacheLocation(
                directory=Path(media_dirs[source_dir_id]) / TTS_CACHE_SUBDIR,
                url_path=f"/media/{source_dir_id}/{TTS_CACHE_SUBDIR}",
                signed=True,
            )
        if not _warned_public_fallback:
            _warned_public_fallback = True
            _LOGGER.warning(
                "No media directory is available for the Alexa TTS cache, so it "
                "is kept in %s, which Home Assistant serves publicly at %s. "
                "Enable the media_source integration (part of default_config) "
                "to fix this",
                UPLOAD_PATH,
                LEGACY_TTS_URL_PATH,
            )
    return TtsCacheLocation(
        directory=Path(hass.config.path(UPLOAD_PATH)),
        url_path=LEGACY_TTS_URL_PATH,
        signed=False,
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
    """Create the cache directory. Run in the executor."""
    location.directory.mkdir(parents=True, exist_ok=True)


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
