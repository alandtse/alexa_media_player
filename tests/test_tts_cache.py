"""Tests for where cloud_say audio is cached and how Amazon is sent to it."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import threading
from unittest.mock import MagicMock, patch

from homeassistant.components.http.auth import STORAGE_KEY
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.setup import async_setup_component
import jwt
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from runtime_test_helpers import install_account

from custom_components.alexa_media.config_flow import OptionsFlowHandler
from custom_components.alexa_media.const import (
    CONF_LEGACY_TTS_WWW,
    CONF_PUBLIC_URL,
    DOMAIN,
    TTS_SIGNED_URL_TTL,
)
from custom_components.alexa_media.media_player import (
    AlexaClient,
    async_setup_platform,
    prepare_tts_cache,
)
from custom_components.alexa_media.tts_cache import (
    TtsCacheLocation,
    async_prepare_cache_location,
    remove_legacy_cache,
    tts_audio_url,
    tts_cache_location,
)

EMAIL = "test@example.com"
PUBLIC_URL = "https://ha.example.com/"


@pytest.fixture(autouse=True)
def _reset_fallback_warning():
    """Each test sees the first fallback warning."""
    with patch(
        "custom_components.alexa_media.tts_cache._warned_public_fallback", False
    ):
        yield


@pytest.fixture(autouse=True)
def config_dir(hass, tmp_path):
    """Keep www/ and media/ writes inside this test's own directory."""
    config = tmp_path / "config"
    config.mkdir()
    hass.config.config_dir = str(config)
    return config


@pytest.fixture
def media_dir(hass, tmp_path):
    """Give hass a local media dir served by media_source."""
    media = tmp_path / "media"
    media.mkdir()
    hass.config.media_dirs = {"local": str(media)}
    hass.config.components.add("media_source")
    return media


def _legacy_dir(hass) -> Path:
    return Path(hass.config.path("www/alexa_tts"))


def _old_audio(hass) -> Path:
    """An announcement cached in www/ by an earlier version."""
    legacy = _legacy_dir(hass)
    legacy.mkdir(parents=True)
    audio = legacy / "old_output.mp3"
    audio.write_bytes(b"x")
    return audio


@pytest.fixture
def read_only_media(media_dir):
    """Make the media dir unwritable. Patched, because root ignores modes."""
    real_mkdir = Path.mkdir

    def _mkdir(self, *args, **kwargs):
        if self.is_relative_to(media_dir):
            raise OSError(30, "Read-only file system", str(self))
        return real_mkdir(self, *args, **kwargs)

    with patch.object(Path, "mkdir", _mkdir):
        yield media_dir


class TestTtsCacheLocation:
    """Choosing the cache directory and its URL path."""

    async def test_defaults_to_local_media_dir(self, hass, media_dir):
        location = tts_cache_location(hass, legacy=False)

        assert location == TtsCacheLocation(
            directory=media_dir / "alexa_tts",
            url_path="/media/local/alexa_tts",
            signed=True,
        )

    async def test_uses_first_media_dir_without_local(self, hass, tmp_path):
        hass.config.media_dirs = {"nas": str(tmp_path / "nas"), "usb": "/usb"}
        hass.config.components.add("media_source")

        location = tts_cache_location(hass, legacy=False)

        assert location.directory == tmp_path / "nas" / "alexa_tts"
        assert location.url_path == "/media/nas/alexa_tts"
        assert location.signed is True

    async def test_legacy_option_keeps_www(self, hass, media_dir):
        location = tts_cache_location(hass, legacy=True)

        assert location.directory == _legacy_dir(hass)
        assert location.url_path == "/local/alexa_tts"
        assert location.signed is False

    async def test_falls_back_to_www_without_media_source(self, hass, tmp_path, caplog):
        hass.config.media_dirs = {"local": str(tmp_path)}
        if "media_source" in hass.config.components:
            hass.config.components.remove("media_source")

        location = tts_cache_location(hass, legacy=False)

        assert location.directory == _legacy_dir(hass)
        assert location.signed is False
        assert caplog.text.count("serves publicly") == 1

        tts_cache_location(hass, legacy=False)
        assert caplog.text.count("serves publicly") == 1

    async def test_falls_back_to_www_without_media_dirs(self, hass, caplog):
        hass.config.components.add("media_source")
        hass.config.media_dirs = {}

        assert tts_cache_location(hass, legacy=False).signed is False
        assert "serves publicly" in caplog.text

    @pytest.mark.parametrize("media_path", ["www", "www/media", "link"])
    async def test_media_dir_inside_www_is_not_private(
        self, hass, config_dir, caplog, media_path
    ):
        """/local/ serves those files too, so a signed link would not protect them."""
        (config_dir / "www" / "media").mkdir(parents=True)
        (config_dir / "link").symlink_to(config_dir / "www")
        hass.config.components.add("media_source")
        hass.config.media_dirs = {"local": str(config_dir / media_path)}

        location = tts_cache_location(hass, legacy=False)

        assert location.directory == _legacy_dir(hass)
        assert location.url_path == "/local/alexa_tts"
        assert location.signed is False
        assert "Every media directory is inside the public www folder" in caplog.text

    async def test_skips_public_media_dir_for_a_private_one(
        self, hass, config_dir, tmp_path, caplog
    ):
        hass.config.components.add("media_source")
        hass.config.media_dirs = {
            "local": str(config_dir / "www"),
            "nas": str(tmp_path / "nas"),
        }

        location = tts_cache_location(hass, legacy=False)

        assert location.directory == tmp_path / "nas" / "alexa_tts"
        assert location.url_path == "/media/nas/alexa_tts"
        assert location.signed is True
        assert "serves publicly" not in caplog.text


class TestTtsAudioUrl:
    """The URL handed to Amazon."""

    async def test_signed_url_expires_and_covers_only_the_file(self, hass, media_dir):
        hass.data[STORAGE_KEY] = "content-user-token-id"
        location = tts_cache_location(hass, legacy=False)

        url = tts_audio_url(hass, PUBLIC_URL, location, "/abc_output.mp3")

        prefix = "https://ha.example.com/media/local/alexa_tts/abc_output.mp3?authSig="
        assert url.startswith(prefix)
        claims = jwt.decode(url[len(prefix) :], options={"verify_signature": False})
        assert claims["path"] == "/media/local/alexa_tts/abc_output.mp3"
        assert claims["iss"] == "content-user-token-id"
        assert claims["exp"] - claims["iat"] == TTS_SIGNED_URL_TTL.total_seconds()

    async def test_legacy_url_is_unsigned_local_path(self, hass):
        location = tts_cache_location(hass, legacy=True)

        url = tts_audio_url(hass, "https://ha.example.com", location, "abc_output.mp3")

        assert url == "https://ha.example.com/local/alexa_tts/abc_output.mp3"


class TestRemoveLegacyCache:
    """Clearing audio left in www/alexa_tts by earlier versions."""

    async def test_removes_cached_audio_and_empty_folder(self, hass):
        legacy = _legacy_dir(hass)
        legacy.mkdir(parents=True)
        (legacy / "a_input.mp3").write_bytes(b"x")
        (legacy / "a_output.mp3").write_bytes(b"x")
        # Left by a conversion that was killed before it could clean up
        (legacy / "b_output.mp3.0123abcd_partial.mp3").write_bytes(b"x")

        await hass.async_add_executor_job(remove_legacy_cache, hass)

        assert not legacy.exists()
        assert legacy.parent.is_dir()  # www/ itself is left alone

    async def test_keeps_files_it_did_not_write(self, hass):
        legacy = _legacy_dir(hass)
        legacy.mkdir(parents=True)
        (legacy / "a_output.mp3").write_bytes(b"x")
        (legacy / "chime.mp3").write_bytes(b"x")

        await hass.async_add_executor_job(remove_legacy_cache, hass)

        assert sorted(p.name for p in legacy.iterdir()) == ["chime.mp3"]

    async def test_no_legacy_folder_is_a_no_op(self, hass):
        await hass.async_add_executor_job(remove_legacy_cache, hass)

        assert not _legacy_dir(hass).exists()

    async def test_unremovable_file_is_logged_not_raised(self, hass, caplog):
        legacy = _legacy_dir(hass)
        legacy.mkdir(parents=True)
        (legacy / "a_output.mp3").write_bytes(b"x")

        with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            await hass.async_add_executor_job(remove_legacy_cache, hass)

        assert (legacy / "a_output.mp3").exists()
        assert "Could not remove" in caplog.text


class TestAsyncPrepareCacheLocation:
    """Falling back when the chosen directory can't be used."""

    async def test_read_only_media_dir_falls_back(self, hass, read_only_media, caplog):
        location = await async_prepare_cache_location(hass, legacy=False)

        assert location.directory == _legacy_dir(hass)
        assert location.url_path == "/local/alexa_tts"
        assert location.signed is False
        assert _legacy_dir(hass).is_dir()
        assert "Read-only file system" in caplog.text

        await async_prepare_cache_location(hass, legacy=False)
        assert caplog.text.count("serves publicly") == 1

    async def test_existing_cache_dir_on_read_only_mount_falls_back(
        self, hass, media_dir, caplog
    ):
        """mkdir succeeds on a directory left from an earlier run."""
        cache = media_dir / "alexa_tts"
        cache.mkdir()

        with patch(
            "custom_components.alexa_media.tts_cache.os.access",
            side_effect=lambda path, mode: Path(path) != cache,
        ):
            location = await async_prepare_cache_location(hass, legacy=False)

        assert location.directory == _legacy_dir(hass)
        assert "is not writable" in caplog.text

    async def test_uses_media_dir_again_once_writable(self, hass, media_dir):
        with patch(
            "custom_components.alexa_media.tts_cache.os.access",
            side_effect=lambda path, mode: media_dir not in Path(path).parents,
        ):
            assert not (await async_prepare_cache_location(hass, False)).signed

        assert (await async_prepare_cache_location(hass, False)).signed

    async def test_unusable_legacy_dir_raises(self, hass):
        with (
            patch.object(Path, "mkdir", side_effect=PermissionError("denied")),
            pytest.raises(PermissionError),
        ):
            await async_prepare_cache_location(hass, legacy=True)


class TestPrepareTtsCache:
    """Platform setup creates the cache and clears the public one."""

    async def test_creates_media_cache_and_clears_www(self, hass, media_dir):
        _old_audio(hass)

        await prepare_tts_cache(hass, {})

        assert (media_dir / "alexa_tts").is_dir()
        assert not _legacy_dir(hass).exists()

    async def test_legacy_option_keeps_www_cache(self, hass, media_dir):
        audio = _old_audio(hass)

        await prepare_tts_cache(hass, {"options": {CONF_LEGACY_TTS_WWW: True}})

        assert audio.exists()
        assert not (media_dir / "alexa_tts").exists()

    @pytest.mark.parametrize("loaded", [True, False])
    async def test_keeps_www_cache_another_account_uses(self, hass, media_dir, loaded):
        """Setting up a default account must not delete a legacy account's audio."""
        audio = _old_audio(hass)
        other = MockConfigEntry(
            domain=DOMAIN,
            data={"email": "legacy@example.com", "url": "amazon.com"},
            options={CONF_LEGACY_TTS_WWW: True},
            unique_id="legacy@example.com - amazon.com",
        )
        other.add_to_hass(hass)
        if loaded:
            install_account(hass, "legacy@example.com", {"options": other.options})
        account = install_account(hass, EMAIL, {"options": {}})

        await prepare_tts_cache(hass, account)

        assert audio.exists()
        assert (media_dir / "alexa_tts").is_dir()

        # Once the other account stops using it, the next setup clears it.
        hass.config_entries.async_update_entry(
            other, options={CONF_LEGACY_TTS_WWW: False}
        )
        await prepare_tts_cache(hass, account)
        assert not audio.exists()

    async def test_disabled_legacy_account_does_not_block_cleanup(
        self, hass, media_dir
    ):
        audio = _old_audio(hass)
        MockConfigEntry(
            domain=DOMAIN,
            options={CONF_LEGACY_TTS_WWW: True},
            disabled_by=ConfigEntryDisabler.USER,
        ).add_to_hass(hass)

        await prepare_tts_cache(hass, {})

        assert not audio.exists()

    async def test_fallback_keeps_www_cache(self, hass, read_only_media):
        audio = _old_audio(hass)

        await prepare_tts_cache(hass, {})

        assert audio.exists()

    async def test_setup_keeps_cache_when_media_dir_is_www(self, hass, config_dir):
        """The folder being cleared must never be the one in use."""
        audio = _old_audio(hass)
        hass.config.components.add("media_source")
        hass.config.media_dirs = {"local": str(config_dir / "www")}

        await prepare_tts_cache(hass, {})

        assert audio.exists()

    async def test_platform_setup_survives_unreadable_www(
        self, hass, media_dir, caplog
    ):
        """Failing to clear the old cache must not cost the user their players."""
        install_account(hass, EMAIL, {"options": {}})
        real_is_dir = Path.is_dir

        def _is_dir(self, *args, **kwargs):
            if self == _legacy_dir(hass):
                raise PermissionError("denied")
            return real_is_dir(self, *args, **kwargs)

        with (
            patch.object(Path, "is_dir", _is_dir),
            patch(
                "custom_components.alexa_media.media_player.add_devices",
                return_value=True,
            ) as add,
        ):
            assert await async_setup_platform(
                hass, {"email": EMAIL, "url": "amazon.com"}, MagicMock()
            )

        add.assert_called_once()
        assert "Could not clear the old public TTS cache: denied" in caplog.text
        assert (media_dir / "alexa_tts").is_dir()

    async def test_platform_setup_survives_unusable_cache(
        self, hass, media_dir, caplog
    ):
        """No usable cache at all must not cost the user their media players."""
        install_account(hass, EMAIL, {"options": {}})
        add_devices = MagicMock()

        with (
            patch.object(Path, "mkdir", side_effect=PermissionError("denied")),
            patch(
                "custom_components.alexa_media.media_player.add_devices",
                return_value=True,
            ) as add,
        ):
            assert await async_setup_platform(
                hass, {"email": EMAIL, "url": "amazon.com"}, add_devices
            )

        add.assert_called_once()
        assert "Could not create the Alexa TTS cache: denied" in caplog.text


def test_manifest_sets_up_media_source_first():
    """Without this ordering the public folder can be chosen during startup."""
    manifest = json.loads(
        Path("custom_components/alexa_media/manifest.json").read_text(encoding="utf-8")
    )
    assert "media_source" in manifest["after_dependencies"]


def _client(hass, options) -> AlexaClient:
    """An AlexaClient with just what async_play_tts_cloud_say touches."""
    client = AlexaClient.__new__(AlexaClient)
    client.hass = hass
    client._login = MagicMock(email=EMAIL, url="amazon.com")
    client.email = EMAIL

    async def _send(message):
        client.sent = message

    client.async_send_tts = _send
    install_account(hass, EMAIL, {"options": {CONF_PUBLIC_URL: PUBLIC_URL, **options}})
    return client


def _fake_download(url, path):
    Path(path).write_bytes(b"downloaded")


def _fake_ffmpeg(command, check):
    Path(command[-1]).write_bytes(b"converted")
    return MagicMock(returncode=0)


@contextmanager
def _resolves_to(path):
    """Make media-source://tts/x resolve to a TTS proxy path."""
    with (
        patch(
            "custom_components.alexa_media.media_player.media_source.is_media_source_id",
            return_value=True,
        ),
        patch(
            "custom_components.alexa_media.media_player.media_source.async_resolve_media",
            return_value=MagicMock(url=path),
        ),
        patch(
            "custom_components.alexa_media.media_player.async_process_play_media_url",
            return_value=f"http://homeassistant.local:8123{path}",
        ),
    ):
        yield


class TestCloudSay:
    """End to end through async_play_tts_cloud_say."""

    @pytest.fixture(autouse=True)
    def _no_network(self):
        with (
            patch(
                "custom_components.alexa_media.media_player.urllib.request.urlretrieve",
                side_effect=_fake_download,
            ),
            patch(
                "custom_components.alexa_media.media_player.subprocess.run",
                side_effect=_fake_ffmpeg,
            ) as run,
        ):
            self.ffmpeg = run
            yield

    async def test_announcement_from_media_source(self, hass, media_dir):
        hass.data[STORAGE_KEY] = "content-user-token-id"
        client = _client(hass, {})
        resolved = MagicMock(url="/api/tts_proxy/abc123_en-us_piper.mp3")

        with _resolves_to(resolved.url):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        output = media_dir / "alexa_tts" / "abc123_en-us_piper_output.mp3"
        assert output.read_bytes() == b"converted"
        assert not (media_dir / "alexa_tts" / "abc123_en-us_piper_input.mp3").exists()
        assert (
            "/media/local/alexa_tts/abc123_en-us_piper_output.mp3?authSig="
            in client.sent
        )
        assert not _legacy_dir(hass).exists()

    async def test_cached_output_is_reused(self, hass, media_dir):
        hass.data[STORAGE_KEY] = "content-user-token-id"
        client = _client(hass, {})
        cache = media_dir / "alexa_tts"
        cache.mkdir()
        (cache / "abc123_output.mp3").write_bytes(b"cached")
        resolved = MagicMock(url="/api/tts_proxy/abc123.mp3")

        with _resolves_to(resolved.url):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        self.ffmpeg.assert_not_called()
        assert (cache / "abc123_output.mp3").read_bytes() == b"cached"

    async def test_legacy_option_keeps_public_local_url(self, hass, media_dir):
        client = _client(hass, {CONF_LEGACY_TTS_WWW: True})
        resolved = MagicMock(url="/api/tts_proxy/abc123.mp3")

        with _resolves_to(resolved.url):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        assert (_legacy_dir(hass) / "abc123_output.mp3").exists()
        assert client.sent == (
            "<audio src='https://ha.example.com/local/alexa_tts/abc123_output.mp3' />"
        )

    async def test_failed_conversion_leaves_no_files_and_is_retried(
        self, hass, media_dir
    ):
        """A partial output must not be replayed as a cached announcement."""
        hass.data[STORAGE_KEY] = "content-user-token-id"
        client = _client(hass, {})
        client.sent = None
        cache = media_dir / "alexa_tts"

        def _fail(command, check):
            Path(command[-1]).write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, command)

        self.ffmpeg.side_effect = _fail
        with (
            _resolves_to("/api/tts_proxy/abc123.mp3"),
            pytest.raises(subprocess.CalledProcessError),
        ):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        assert list(cache.iterdir()) == []
        assert client.sent is None

        self.ffmpeg.side_effect = _fake_ffmpeg
        with _resolves_to("/api/tts_proxy/abc123.mp3"):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        assert [p.name for p in cache.iterdir()] == ["abc123_output.mp3"]
        assert (cache / "abc123_output.mp3").read_bytes() == b"converted"

    async def test_failed_download_leaves_no_files(self, hass, media_dir):
        client = _client(hass, {})

        def _cut_off(url, path):
            Path(path).write_bytes(b"part")
            raise OSError("connection reset")

        with (
            _resolves_to("/api/tts_proxy/abc123.mp3"),
            patch(
                "custom_components.alexa_media.media_player.urllib.request.urlretrieve",
                side_effect=_cut_off,
            ),
            pytest.raises(OSError, match="connection reset"),
        ):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        assert list((media_dir / "alexa_tts").iterdir()) == []

    async def test_failed_call_keeps_audio_another_echo_is_playing(
        self, hass, media_dir
    ):
        """Two Echos play the same TTS; one download fails after the other is done."""
        hass.data[STORAGE_KEY] = "content-user-token-id"
        clients = [_client(hass, {}), _client(hass, {})]
        for client in clients:
            client.sent = None
        both_downloading = threading.Barrier(2, timeout=5)
        first_call_done = threading.Event()

        def _download(url, path):
            # Neither call finds a cached file, so both get as far as downloading.
            if both_downloading.wait() == 0:
                _fake_download(url, path)
                return
            assert first_call_done.wait(5)
            raise OSError("connection reset")

        with (
            _resolves_to("/api/tts_proxy/abc123.mp3"),
            patch(
                "custom_components.alexa_media.media_player.urllib.request.urlretrieve",
                new=_download,  # a mock would run on the event loop
            ),
        ):
            calls = [
                asyncio.create_task(
                    client.async_play_tts_cloud_say(
                        PUBLIC_URL, "media-source://tts/x", announce=True
                    )
                )
                for client in clients
            ]
            await asyncio.wait(calls, return_when=asyncio.FIRST_COMPLETED)
            first_call_done.set()
            results = await asyncio.gather(*calls, return_exceptions=True)

        assert [str(result) for result in results if result] == ["connection reset"]
        assert [client.sent is None for client in clients].count(True) == 1
        cache = media_dir / "alexa_tts"
        assert [p.name for p in cache.iterdir()] == ["abc123_output.mp3"]
        assert (cache / "abc123_output.mp3").read_bytes() == b"converted"

    async def test_read_only_media_dir_writes_and_links_to_www(
        self, hass, read_only_media
    ):
        """The file and the URL both move to the fallback location."""
        client = _client(hass, {})

        with _resolves_to("/api/tts_proxy/abc123.mp3"):
            await client.async_play_tts_cloud_say(
                PUBLIC_URL, "media-source://tts/x", announce=True
            )

        assert (_legacy_dir(hass) / "abc123_output.mp3").exists()
        assert client.sent == (
            "<audio src='https://ha.example.com/local/alexa_tts/abc123_output.mp3' />"
        )


async def test_options_flow_offers_legacy_tts_www_off_by_default():
    """The options form has the opt-out, unset by default."""
    entry = MagicMock()
    entry.options = {}
    entry.data = {}
    flow = OptionsFlowHandler(entry)
    flow.hass = MagicMock()
    flow.handler = entry.entry_id
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow._config_entry = entry
    flow.async_show_form = MagicMock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )

    result = await flow.async_step_init()

    schema = result["data_schema"].schema
    key = next(k for k in schema if k == CONF_LEGACY_TTS_WWW)
    assert key.default() is False


async def test_signed_url_is_served_without_login_and_unsigned_is_not(
    hass, hass_client_no_auth, tmp_path
):
    """Amazon can fetch the signed link without credentials; nobody else can."""
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "media_source", {})
    await hass.async_block_till_done()
    location = tts_cache_location(hass, legacy=False)
    location.directory.mkdir(parents=True)
    (location.directory / "abc_output.mp3").write_bytes(b"ID3audio")
    client = await hass_client_no_auth()

    signed = tts_audio_url(hass, "", location, "abc_output.mp3")
    ok = await client.get(signed)
    unsigned = await client.get("/media/local/alexa_tts/abc_output.mp3")
    public = await client.get("/local/alexa_tts/abc_output.mp3")

    assert ok.status == 200
    assert await ok.read() == b"ID3audio"
    assert unsigned.status == 401
    assert public.status == 404
