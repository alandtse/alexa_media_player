"""Tests for helpers module.

Tests the helper functions using pytest-homeassistant-custom-component.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from alexapy.errors import AlexapyLoginError, AlexapyTooManyRequestsError
import pytest
from runtime_test_helpers import install_account

from custom_components.alexa_media.const import DATA_ALEXAMEDIA
from custom_components.alexa_media.helpers import (
    _existing_serials,
    add_devices,
    async_send_playback_mode,
    is_http2_enabled,
    last_called_target_key,
    report_relogin_required,
    safe_get,
)

# =============================================================================
# Tests for _existing_serials function
# =============================================================================


def test_existing_serials_no_accounts():
    """Test _existing_serials returns empty list when no accounts data."""
    hass = MagicMock()
    login_obj = MagicMock()
    login_obj.email = "test@example.com"
    hass.data = {}

    result = _existing_serials(hass, login_obj)
    assert result == []


def test_existing_serials_no_email():
    """Test _existing_serials returns empty list when email not in accounts."""
    hass = MagicMock()
    login_obj = MagicMock()
    login_obj.email = "test@example.com"

    result = _existing_serials(hass, login_obj)
    assert result == []


def test_existing_serials_with_devices():
    """Test _existing_serials returns device serials."""
    hass = MagicMock()
    login_obj = MagicMock()
    email = "test@example.com"
    login_obj.email = email

    install_account(
        hass,
        email,
        {
            "entities": {"media_player": {"device1": {}, "device2": {}}},
            "devices": {"media_player": {"device1": {}, "device2": {}}},
        },
    )

    result = _existing_serials(hass, login_obj)
    assert sorted(result) == ["device1", "device2"]


def test_existing_serials_with_app_devices():
    """Test _existing_serials includes app device serial numbers."""
    hass = MagicMock()
    login_obj = MagicMock()
    email = "test@example.com"
    login_obj.email = email

    install_account(
        hass,
        email,
        {
            "entities": {"media_player": {"device1": {}}},
            "devices": {
                "media_player": {
                    "device1": {
                        "appDeviceList": [
                            {"serialNumber": "app1"},
                            {"serialNumber": "app2"},
                            {"serialNumber": "device1"},
                        ]
                    }
                }
            },
        },
    )

    result = _existing_serials(hass, login_obj)
    assert sorted(result) == ["app1", "app2", "device1", "device1"]


def test_existing_serials_with_invalid_app_devices():
    """Test _existing_serials handles app devices without serialNumber."""
    hass = MagicMock()
    login_obj = MagicMock()
    email = "test@example.com"
    login_obj.email = email

    install_account(
        hass,
        email,
        {
            "entities": {"media_player": {"device1": {}}},
            "devices": {
                "media_player": {
                    "device1": {
                        "appDeviceList": [
                            {"invalid": "data"},
                            {"serialNumber": "app1"},
                        ]
                    }
                }
            },
        },
    )

    result = _existing_serials(hass, login_obj)
    assert sorted(result) == ["app1", "device1"]


# =============================================================================
# Tests for add_devices function
# =============================================================================


class TestAddDevices:
    """Test the add_devices function."""

    @pytest.mark.asyncio
    async def test_add_devices_success(self):
        """Test successful device addition."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        devices = [device1, device2]

        add_devices_callback = MagicMock()

        result = await add_devices("test_account", devices, add_devices_callback)

        assert result is True
        add_devices_callback.assert_called_once_with(devices, False)

    @pytest.mark.asyncio
    async def test_add_devices_empty_list(self):
        """Test adding empty device list returns True without calling callback."""
        devices = []
        add_devices_callback = MagicMock()

        result = await add_devices("test_account", devices, add_devices_callback)

        assert result is True
        add_devices_callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_devices_with_include_filter(self):
        """Test device filtering with include filter."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        devices = [device1, device2]

        add_devices_callback = MagicMock()
        include_filter = ["Device 1"]

        result = await add_devices(
            "test_account", devices, add_devices_callback, include_filter=include_filter
        )

        assert result is True
        add_devices_callback.assert_called_once_with([device1], False)

    @pytest.mark.asyncio
    async def test_include_filter_keeps_child_switch_of_included_echo(self):
        """An included Echo must keep its child switches."""
        echo_client = MagicMock()
        echo_client._device_name = "Kitchen"
        child = MagicMock(spec=[])
        child.name = None
        child._client = echo_client
        child._unique_id_suffix = "do not disturb"
        echo = MagicMock(spec=[])
        echo.name = "Kitchen"
        devices = [echo, child]

        add_devices_callback = MagicMock()
        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=["Kitchen"],
        )

        assert result is True
        add_devices_callback.assert_called_once_with(devices, False)

    @pytest.mark.asyncio
    async def test_exclude_wins_over_included_echo_and_its_child(self):
        """An excluded Echo and its child switches stay out in include mode."""
        echo_client = MagicMock()
        echo_client._device_name = "Kitchen"
        child = MagicMock(spec=[])
        child.name = None
        child._client = echo_client
        child._unique_id_suffix = "do not disturb"
        echo = MagicMock(spec=[])
        echo.name = "Kitchen"
        devices = [echo, child]

        add_devices_callback = MagicMock()
        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=["Kitchen"],
            exclude_filter=["Kitchen"],
        )

        assert result is True
        add_devices_callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_devices_with_exclude_filter(self):
        """Test device filtering with exclude filter."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        devices = [device1, device2]

        add_devices_callback = MagicMock()
        exclude_filter = ["Device 2"]

        result = await add_devices(
            "test_account", devices, add_devices_callback, exclude_filter=exclude_filter
        )

        assert result is True
        add_devices_callback.assert_called_once_with([device1], False)

    @pytest.mark.asyncio
    async def test_add_devices_filtered_to_empty(self):
        """Test when filtering results in no devices to add."""
        device1 = MagicMock()
        device1.name = "Device 1"
        devices = [device1]

        add_devices_callback = MagicMock()
        exclude_filter = ["Device 1"]

        result = await add_devices(
            "test_account", devices, add_devices_callback, exclude_filter=exclude_filter
        )

        assert result is True
        add_devices_callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_devices_include_and_exclude_filters(self):
        """Test device filtering with both include and exclude filters."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        device3 = MagicMock()
        device3.name = "Device 3"
        devices = [device1, device2, device3]

        add_devices_callback = MagicMock()
        include_filter = ["Device 1", "Device 2"]
        exclude_filter = ["Device 2"]

        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=include_filter,
            exclude_filter=exclude_filter,
        )

        assert result is True
        add_devices_callback.assert_called_once_with([device1], False)


class TestAddDevicesFilterDefaults:
    """Regression tests for add_devices filter default value handling.

    These tests verify the fix for the "[] or x" logic bug where the incorrect
    pattern "[] or include_filter" would return None when include_filter=None,
    instead of properly defaulting to an empty list.
    """

    @pytest.mark.asyncio
    async def test_add_devices_with_none_include_filter_adds_all_devices(self):
        """Test that None include_filter defaults to empty list and adds all devices."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        devices = [device1, device2]

        add_devices_callback = MagicMock()

        result = await add_devices(
            "test_account", devices, add_devices_callback, include_filter=None
        )

        assert result is True
        add_devices_callback.assert_called_once_with(devices, False)

    @pytest.mark.asyncio
    async def test_add_devices_with_none_exclude_filter_adds_all_devices(self):
        """Test that None exclude_filter defaults to empty list and adds all devices."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        devices = [device1, device2]

        add_devices_callback = MagicMock()

        result = await add_devices(
            "test_account", devices, add_devices_callback, exclude_filter=None
        )

        assert result is True
        add_devices_callback.assert_called_once_with(devices, False)

    @pytest.mark.asyncio
    async def test_add_devices_with_both_filters_none_adds_all_devices(self):
        """Test that both filters being None adds all devices without filtering."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        device3 = MagicMock()
        device3.name = "Device 3"
        devices = [device1, device2, device3]

        add_devices_callback = MagicMock()

        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=None,
            exclude_filter=None,
        )

        assert result is True
        add_devices_callback.assert_called_once_with(devices, False)

    @pytest.mark.asyncio
    async def test_add_devices_none_include_with_explicit_exclude(self):
        """Test that None include_filter with explicit exclude_filter works."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        device3 = MagicMock()
        device3.name = "Device 3"
        devices = [device1, device2, device3]

        add_devices_callback = MagicMock()

        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=None,
            exclude_filter=["Device 2"],
        )

        assert result is True
        add_devices_callback.assert_called_once_with([device1, device3], False)

    @pytest.mark.asyncio
    async def test_add_devices_explicit_include_with_none_exclude(self):
        """Test that explicit include_filter with None exclude_filter works."""
        device1 = MagicMock()
        device1.name = "Device 1"
        device2 = MagicMock()
        device2.name = "Device 2"
        device3 = MagicMock()
        device3.name = "Device 3"
        devices = [device1, device2, device3]

        add_devices_callback = MagicMock()

        result = await add_devices(
            "test_account",
            devices,
            add_devices_callback,
            include_filter=["Device 1", "Device 3"],
            exclude_filter=None,
        )

        assert result is True
        add_devices_callback.assert_called_once_with([device1, device3], False)


# =============================================================================
# Tests for is_http2_enabled function
# =============================================================================


def make_hass_data_http2(data: dict | None):
    """Return a hass-like mock object with a data attribute."""
    if data is None:
        return None
    hass = MagicMock()
    hass.data = data
    return hass


def test_is_http2_enabled_hass_none():
    """Test that is_http2_enabled returns False when hass is None."""
    assert is_http2_enabled(None, "test@example.com") is False


def test_is_http2_enabled_http2_none():
    """Test that http2 set to None results in a False return value."""
    hass = MagicMock()
    install_account(hass, "test@example.com", {"http2": None})

    assert is_http2_enabled(hass, "test@example.com") is False


def test_is_http2_enabled_http2_object():
    """Test that a non-None http2 object results in a True return value."""
    mock_http2_client = MagicMock()

    hass = MagicMock()
    install_account(hass, "test@example.com", {"http2": mock_http2_client})

    assert is_http2_enabled(hass, "test@example.com") is True


def test_last_called_target_key_disambiguates_marketplaces():
    """Shared emails keep one last-called target per marketplace."""
    assert last_called_target_key("e@example.com", "kitchen", None) == "last_called"
    assert (
        last_called_target_key("e@example.com", "kitchen_2", None)
        == "last_called_e@example.com"
    )
    assert (
        last_called_target_key("e@example.com", "kitchen", "amazon.com", duplicate=True)
        == "last_called_e@example.com_amazon.com"
    )
    assert (
        last_called_target_key(
            "e@example.com", "kitchen", None, entry_id="entry", duplicate=True
        )
        == "last_called_e@example.com_entry"
    )


def test_is_http2_enabled_uses_the_marketplace_url():
    """Two entries with the same email keep their own HTTP/2 state."""
    hass = MagicMock()
    install_account(hass, "test@example.com", {"http2": MagicMock()}, url="amazon.com")
    install_account(hass, "test@example.com", {"http2": None}, url="amazon.co.uk")

    assert is_http2_enabled(hass, "test@example.com", "amazon.com") is True
    assert is_http2_enabled(hass, "test@example.com", "amazon.co.uk") is False


# =============================================================================
# Tests for safe_get function
# =============================================================================


def test_safe_get_simple_path():
    """Test that simple path list is correctly joined with dots."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "test@example.com"

        result = safe_get({"config": {}}, ["config", "email"])

        mock_dictor.assert_called_once()
        args = mock_dictor.call_args[0]
        assert args[1] == "config.email"
        assert result == "test@example.com"


def test_safe_get_escapes_dots_in_keys():
    """Test that dots in key names are properly escaped."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "test@example.com"

        result = safe_get({}, ["config", "user.email"])

        args = mock_dictor.call_args[0]
        assert args[1] == "config.user\\.email"
        assert result == "test@example.com"


def test_safe_get_multiple_dots_in_key():
    """Test that multiple dots in a single key are all escaped."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        safe_get({}, ["config", "user.email.primary"])

        args = mock_dictor.call_args[0]
        assert args[1] == "config.user\\.email\\.primary"


def test_safe_get_integer_path_segment():
    """Test that integer path segments are converted to strings."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        safe_get({}, ["items", 0, "name"])

        args = mock_dictor.call_args[0]
        assert args[1] == "items.0.name"


def test_safe_get_forwards_default_value():
    """Test that default value is forwarded as positional arg."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "default@example.com"

        safe_get({}, ["config", "email"], "default@example.com")

        args = mock_dictor.call_args[0]
        assert len(args) == 3
        assert args[2] == "default@example.com"


def test_safe_get_forwards_kwargs():
    """Test that kwargs are forwarded to dictor."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        safe_get({}, ["config", "email"], ignorecase=True, checknone=False)

        kwargs = mock_dictor.call_args[1]
        assert kwargs["ignorecase"] is True
        assert kwargs["checknone"] is False


def test_safe_get_empty_path_raises():
    """Test that empty path_list raises ValueError."""
    with pytest.raises(ValueError) as exc:
        safe_get({}, [])
    assert "path_list cannot be empty" in str(exc.value)


def test_safe_get_pathsep_kwarg_removed():
    """Test that pathsep kwarg is removed before calling dictor."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        safe_get({}, ["key"], pathsep="/")

        kwargs = mock_dictor.call_args[1]
        assert "pathsep" not in kwargs


def test_safe_get_type_match_returns_value():
    """Test that matching types pass through correctly."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "actual_value"
        result = safe_get({}, ["key"], "default")
        assert result == "actual_value"

        mock_dictor.return_value = [1, 2, 3]
        result = safe_get({}, ["key"], [])
        assert result == [1, 2, 3]

        mock_dictor.return_value = {"a": 1}
        result = safe_get({}, ["key"], {})
        assert result == {"a": 1}

        mock_dictor.return_value = 42
        result = safe_get({}, ["key"], 0)
        assert result == 42


def test_safe_get_type_mismatch_returns_default():
    """Test that type mismatches return the default value."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = 123
        result = safe_get({}, ["key"], "default")
        assert result == "default"

        mock_dictor.return_value = {"a": 1}
        result = safe_get({}, ["key"], [])
        assert result == []

        mock_dictor.return_value = "string"
        result = safe_get({}, ["key"], {})
        assert result == {}

        mock_dictor.return_value = "123"
        result = safe_get({}, ["key"], 0)
        assert result == 0


def test_safe_get_none_result_with_default():
    """Test that None results are returned as-is (no type check)."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = None

        result = safe_get({}, ["key"], "default")
        assert result is None

        result = safe_get({}, ["key"], [])
        assert result is None

        result = safe_get({}, ["key"], {})
        assert result is None


def test_safe_get_no_default_no_type_check():
    """Test that without a default, no type checking occurs."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "string"
        result = safe_get({}, ["key"])
        assert result == "string"

        mock_dictor.return_value = 123
        result = safe_get({}, ["key"])
        assert result == 123

        mock_dictor.return_value = [1, 2, 3]
        result = safe_get({}, ["key"])
        assert result == [1, 2, 3]


def test_safe_get_none_default_no_type_check():
    """Test that None as default doesn't trigger type checking."""
    with patch("custom_components.alexa_media.helpers.dictor") as mock_dictor:
        mock_dictor.return_value = "string"
        result = safe_get({}, ["key"], None)
        assert result == "string"

        mock_dictor.return_value = 123
        result = safe_get({}, ["key"], None)
        assert result == 123


def test_report_relogin_required_fires_without_status_snapshot():
    """A valid login can request recovery before its status is populated."""
    hass = MagicMock()
    login = MagicMock(url="amazon.com", stats={"api_calls": 0})
    login.status = {}

    assert (
        report_relogin_required(hass, login, "test@example.com", require_status=False)
        is True
    )

    hass.bus.async_fire.assert_called_once()
    event = hass.bus.async_fire.call_args
    assert event.args[0] == "alexa_media_relogin_required"
    assert event.kwargs["event_data"]["url"] == "amazon.com"
    assert event.kwargs["event_data"]["stats"] == {"api_calls": 0}


def test_report_relogin_required_requires_status_by_default():
    """Callers that do not opt in keep the previous status guard."""
    hass = MagicMock()
    login = MagicMock(url="amazon.com", stats={"api_calls": 0})
    login.status = {}

    assert report_relogin_required(hass, login, "test@example.com") is False

    hass.bus.async_fire.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AlexapyLoginError("auth"),
        AlexapyTooManyRequestsError("rate"),
        ConnectionError("network"),
    ],
)
async def test_async_send_playback_mode_propagates_request_errors(error):
    """Auth, rate-limit and transport errors are not mistaken for rejection."""
    api = MagicMock()
    api._device = SimpleNamespace(device_serial_number="SERIAL", _device_type="DEVICE")
    api._post_request = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await async_send_playback_mode(api, "shuffle", True)


@pytest.mark.asyncio
async def test_async_send_playback_mode_uses_status_response_contract():
    """A response means acceptance; None means rejection; bad modes are refused."""
    api = MagicMock()
    api._device = SimpleNamespace(device_serial_number="SERIAL", _device_type="DEVICE")
    response = MagicMock()
    api._post_request = AsyncMock(return_value=response)

    assert await async_send_playback_mode(api, "Shuffle", True) is True
    api._post_request.assert_awaited_once_with(
        "/api/np/command",
        data={"type": "ShuffleCommand", "shuffle": True},
        query={"deviceSerialNumber": "SERIAL", "deviceType": "DEVICE"},
    )
    response.release.assert_called_once()

    api._post_request = AsyncMock(return_value=None)
    assert await async_send_playback_mode(api, "repeat", False) is False
    api._post_request.assert_awaited_once_with(
        "/api/np/command",
        data={"type": "RepeatCommand", "repeat": False},
        query={"deviceSerialNumber": "SERIAL", "deviceType": "DEVICE"},
    )

    api._post_request = AsyncMock(return_value=response)
    assert await async_send_playback_mode(api, "next", True) is False
    api._post_request.assert_not_awaited()

    api._post_request = AsyncMock(return_value=object())
    api._device = SimpleNamespace()
    assert await async_send_playback_mode(api, "shuffle", True) is False
    api._post_request.assert_not_awaited()

    api._device = SimpleNamespace(device_serial_number="SERIAL", _device_type="DEVICE")
    assert await async_send_playback_mode(api, "repeat", True) is True
