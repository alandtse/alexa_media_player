"""Edge-case coverage tests for the Alexa Media sensor platform."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import CONF_URL, PERCENTAGE, UnitOfTemperature
from homeassistant.exceptions import ConfigEntryNotReady, NoEntitySpecifiedError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as ha_dt
import pytest

from custom_components.alexa_media import hide_email
from custom_components.alexa_media.const import (
    ALEXA_UNIT_CONVERSION,
    CONF_EXTENDED_ENTITY_DISCOVERY,
    DOMAIN as ALEXA_DOMAIN,
)
from custom_components.alexa_media.sensor import (
    LOCAL_TIMEZONE,
    AirQualitySensor,
    AlarmSensor,
    AlexaAccountAuthenticationSensor,
    AlexaBatterySensor,
    AlexaMediaNotificationSensor,
    ReminderSensor,
    TemperatureSensor,
    TimerSensor,
    _snapshot_sensor_entries,
    async_setup_entry,
    async_setup_platform,
    async_unload_entry,
    create_air_quality_sensors,
    create_battery_sensors,
    create_temperature_sensors,
    lookup_device_info,
)

UTC = datetime.timezone.utc
EMAIL = "test@example.com"


def _client(serial: str = "SERIAL123", timezone: str = "UTC"):
    return SimpleNamespace(
        unique_id=serial,
        device_serial_number=serial,
        assumed_state=False,
        available=True,
        device_name="Echo",
        _timezone=timezone,
        _login=SimpleNamespace(url="amazon.com"),
    )


def _media_player(serial: str, capabilities=("TIMERS_AND_ALARMS", "REMINDERS")):
    return SimpleNamespace(
        unique_id=serial,
        device_serial_number=serial,
        assumed_state=False,
        available=True,
        device_name=f"Echo {serial}",
        _timezone="UTC",
        _login=SimpleNamespace(url="amazon.com"),
        capabilities=list(capabilities),
        device_info={"identifiers": {(ALEXA_DOMAIN, serial)}},
    )


async def test_sensor_setup_platform_requires_account():
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_platform(MagicMock(), {}, MagicMock())


async def test_sensor_setup_platform_from_discovery_info():
    hass = MagicMock()
    coordinator = MagicMock()
    account_dict = {
        "devices": {"media_player": {}},
        "entities": {"media_player": {"SERIAL1": _media_player("SERIAL1")}},
        "options": {},
        "coordinator": coordinator,
    }

    with (
        patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value=account_dict,
        ) as get_account,
        patch(
            "custom_components.alexa_media.sensor.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        result = await async_setup_platform(
            hass,
            {},
            MagicMock(),
            discovery_info={"config": {"email": EMAIL, CONF_URL: "amazon.co.uk"}},
        )

    assert result is True
    get_account.assert_any_call(hass, EMAIL, "amazon.co.uk")
    assert account_dict["entities"]["sensor"] == {}
    add_devices.assert_awaited_once()
    assert add_devices.call_args.args[1] == []


async def test_sensor_setup_platform_builds_notification_sensors_and_extra_types():
    hass = MagicMock()
    coordinator = MagicMock()
    existing = MagicMock()
    serial1 = _media_player("SERIAL1")
    serial2 = _media_player("SERIAL2")
    account_dict = {
        "devices": {
            "media_player": {
                "SERIAL1": {"capabilities": ["TIMERS_AND_ALARMS", "REMINDERS"]},
                "SERIAL2": {"capabilities": ["TIMERS_AND_ALARMS", "REMINDERS"]},
            },
            "temperature": [{"id": "temp"}],
            "aiaqm": [{"id": "aqm"}],
            "binary_sensor": [{"id": "contact", "battery_level": 80}],
        },
        "entities": {
            "media_player": {"SERIAL1": serial1, "SERIAL2": serial2},
            "sensor": {"SERIAL1": {"Alarm": existing}},
        },
        "notifications": {"SERIAL2": {"Alarm": {}, "Timer": {}, "Reminder": {}}},
        "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
        "coordinator": coordinator,
    }

    with (
        patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value=account_dict,
        ),
        patch(
            "custom_components.alexa_media.sensor.create_temperature_sensors",
            AsyncMock(return_value=["temperature"]),
        ) as create_temperature,
        patch(
            "custom_components.alexa_media.sensor.create_air_quality_sensors",
            AsyncMock(return_value=["air_quality"]),
        ) as create_air_quality,
        patch(
            "custom_components.alexa_media.sensor.create_battery_sensors",
            MagicMock(return_value=["battery"]),
        ) as create_battery,
        patch(
            "custom_components.alexa_media.sensor.add_devices",
            AsyncMock(return_value=True),
        ) as add_devices,
    ):
        result = await async_setup_platform(
            hass,
            {
                "email": EMAIL,
                "debug": True,
                "include_devices": ["Echo"],
                "exclude_devices": [],
            },
            MagicMock(),
        )

    assert result is True
    sensors = account_dict["entities"]["sensor"]["SERIAL2"]
    assert isinstance(sensors["Alarm"], AlarmSensor)
    assert isinstance(sensors["Timer"], TimerSensor)
    assert isinstance(sensors["Reminder"], ReminderSensor)
    assert account_dict["entities"]["sensor"]["SERIAL1"] == {"Alarm": existing}
    create_temperature.assert_awaited_once()
    create_air_quality.assert_awaited_once()
    create_battery.assert_called_once()
    devices = add_devices.call_args.args[1]
    assert devices[:3] == [
        sensors["Alarm"],
        sensors["Timer"],
        sensors["Reminder"],
    ]
    assert devices[-3:] == ["temperature", "air_quality", "battery"]
    assert len(devices) == 6
    assert add_devices.call_args.args[3] == ["Echo"]


async def test_sensor_setup_platform_waits_for_missing_media_player():
    hass = MagicMock()
    account_dict = {
        "devices": {"media_player": {"MISSING": _media_player("MISSING")}},
        "entities": {"media_player": {}, "sensor": {}},
        "options": {},
        "coordinator": MagicMock(),
    }
    with (
        patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value=account_dict,
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_platform(hass, {"email": EMAIL}, MagicMock())


async def test_sensor_setup_platform_skips_battery_when_extended_discovery_off():
    hass = MagicMock()
    account_dict = {
        "devices": {
            "media_player": {},
            "temperature": [{"id": "t"}],
            "aiaqm": [{"id": "a"}],
            "binary_sensor": [{"id": "b", "battery_level": 90}],
        },
        "entities": {"media_player": {}, "sensor": {}},
        "options": {CONF_EXTENDED_ENTITY_DISCOVERY: False},
        "coordinator": MagicMock(),
    }
    with (
        patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value=account_dict,
        ),
        patch(
            "custom_components.alexa_media.sensor.create_temperature_sensors",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.alexa_media.sensor.create_air_quality_sensors",
            AsyncMock(return_value=[]),
        ),
        patch(
            "custom_components.alexa_media.sensor.create_battery_sensors",
            MagicMock(return_value=["battery"]),
        ) as create_battery,
        patch(
            "custom_components.alexa_media.sensor.add_devices",
            AsyncMock(return_value=True),
        ),
    ):
        await async_setup_platform(hass, {"email": EMAIL}, MagicMock())

    create_battery.assert_not_called()


async def test_sensor_setup_entry_returns_false_when_platform_fails():
    with patch(
        "custom_components.alexa_media.sensor.async_setup_platform",
        AsyncMock(return_value=False),
    ):
        assert await async_setup_entry(MagicMock(), MagicMock(), MagicMock()) is False


async def test_sensor_setup_entry_forwards_account_sensor_once():
    hass = MagicMock()
    entry = MagicMock(entry_id="entry-1")
    account = {}
    add_devices = MagicMock()
    with (
        patch(
            "custom_components.alexa_media.sensor.async_setup_platform",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.alexa_media.sensor.get_account_for_entry_or_email",
            return_value=account,
        ),
    ):
        assert await async_setup_entry(hass, entry, add_devices) is True
        first = add_devices.call_args.args[0][0]
        assert isinstance(first, AlexaAccountAuthenticationSensor)
        assert account["sensor_add_devices"] is add_devices
        assert account["account_sensor_forwarded"] is True
        add_devices.reset_mock()
        assert await async_setup_entry(hass, entry, add_devices) is True
        add_devices.assert_not_called()


async def test_sensor_unload_entry_removes_normal_and_nested_sensors():
    nested = MagicMock(async_remove=AsyncMock())
    alarm = MagicMock(async_remove=AsyncMock())
    account_dict = {
        "entities": {
            "sensor": {
                "SERIAL1": {"Air_Quality": {"uid": nested}},
                "SERIAL2": {"Alarm": alarm},
            }
        }
    }
    entry = MagicMock()
    with patch(
        "custom_components.alexa_media.sensor.get_account_for_entry_or_email",
        return_value=account_dict,
    ) as get_account:
        assert await async_unload_entry(MagicMock(), entry) is True

    get_account.assert_called_once()
    nested.async_remove.assert_awaited_once()
    alarm.async_remove.assert_awaited_once()
    assert account_dict["entities"]["sensor"] == {}


async def test_create_temperature_sensors_echo_and_aiaqm():
    coordinator = MagicMock()
    coordinator.data = {}
    account_dict = {
        "coordinator": coordinator,
        "entities": {
            "sensor": {},
            "media_player": {
                "SERIAL1": SimpleNamespace(
                    device_info={"identifiers": {(ALEXA_DOMAIN, "SERIAL1")}}
                )
            },
        },
    }
    entities = [
        {"id": "temp1", "name": "Living Room", "device_serial": "SERIAL1"},
        {
            "id": "temp2",
            "name": "Office AQM",
            "device_serial": "AIAQM1",
            "is_aiaqm": True,
        },
    ]
    with patch(
        "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
        return_value={"value": 21.5, "scale": "CELSIUS"},
    ):
        devices = await create_temperature_sensors(account_dict, entities, debug=True)

    assert len(devices) == 2
    echo_sensor, aqm_sensor = devices
    assert echo_sensor._attr_native_value == 21.5
    assert echo_sensor._attr_native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert echo_sensor._attr_device_info["identifiers"] == {(ALEXA_DOMAIN, "SERIAL1")}
    assert "serial_number" not in echo_sensor._attr_device_info
    assert aqm_sensor._attr_device_info["identifiers"] == {(ALEXA_DOMAIN, "AIAQM1")}
    assert aqm_sensor._attr_device_info["serial_number"] == "AIAQM1"
    assert aqm_sensor._attr_device_info["manufacturer"] == "Amazon"
    assert aqm_sensor._attr_device_info["model"] == "Indoor Air Quality Monitor"
    assert account_dict["entities"]["sensor"]["SERIAL1"]["Temperature"] is echo_sensor
    assert account_dict["entities"]["sensor"]["AIAQM1"]["Temperature"] is aqm_sensor
    with patch(
        "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
        return_value={"value": 21.5, "scale": "CELSIUS"},
    ):
        assert await create_temperature_sensors(account_dict, entities) == []
    assert account_dict["entities"]["sensor"]["SERIAL1"]["Temperature"] is echo_sensor
    assert account_dict["entities"]["sensor"]["AIAQM1"]["Temperature"] is aqm_sensor


def test_lookup_device_info_matches_echo_and_handles_missing_info():
    media_with_info = SimpleNamespace(
        device_info={"identifiers": {(ALEXA_DOMAIN, "SERIAL1")}}
    )
    media_without_info = SimpleNamespace(device_info=None)
    media_without_ids = SimpleNamespace(device_info={})
    media_empty_ids = SimpleNamespace(device_info={"identifiers": set()})
    account_dict = {
        "entities": {
            "media_player": {
                "NOINFO": media_without_info,
                "NOIDS": media_without_ids,
                "EMPTY": media_empty_ids,
                "SERIAL1": media_with_info,
            }
        }
    }

    assert lookup_device_info(account_dict, "SERIAL1") == (
        ALEXA_DOMAIN,
        "SERIAL1",
    )
    assert lookup_device_info(account_dict, "NOINFO") is None
    assert lookup_device_info(account_dict, "NOIDS") is None
    assert lookup_device_info(account_dict, "EMPTY") is None
    assert lookup_device_info(account_dict, "UNKNOWN") is None


async def test_create_air_quality_sensors_skips_bad_entries_and_creates_variants():
    coordinator = MagicMock()
    account_dict = {"coordinator": coordinator, "entities": {"sensor": {}}}
    entities = [
        {
            "id": "aq1",
            "name": "Office AQM",
            "device_serial": "AIAQM1",
            "sensors": [
                {"sensorType": None, "instance": "1"},
                {"sensorType": "Alexa.AirQuality.CarbonMonoxide"},
                {
                    "sensorType": "Alexa.AirQuality.Humidity",
                    "instance": "1",
                    "unit": "Alexa.Unit.Percent",
                },
                {
                    "sensorType": "Alexa.AirQuality.Humidity",
                    "instance": "2",
                    "unit": "Alexa.Unit.Percent",
                },
                {
                    "sensorType": "Alexa.AirQuality.ParticulateMatterPM10",
                    "instance": "3",
                    "unit": "Alexa.Unit.Density.MicroGramsPerCubicMeter",
                },
                {
                    "sensorType": "Alexa.AirQuality.Custom",
                    "instance": "4",
                    "unit": "Unknown.Unit",
                },
            ],
        },
        {
            "id": "aq2",
            "name": "No Subsensors",
            "device_serial": "AIAQM2",
            "sensors": [],
        },
        {
            "id": "aq3",
            "name": "No Serial",
            "sensors": [
                {
                    "sensorType": "Alexa.AirQuality.Humidity",
                    "instance": "1",
                    "unit": "Alexa.Unit.Percent",
                }
            ],
        },
    ]
    with patch(
        "custom_components.alexa_media.sensor.parse_air_quality_from_coordinator",
        return_value=42,
    ):
        devices = await create_air_quality_sensors(account_dict, entities, debug=True)

    assert len(devices) == 3
    humidity, pm10, custom = devices
    assert humidity.translation_key == "air_quality_humidity"
    assert humidity.device_class == "humidity"
    assert humidity.unique_id == "aq1_humidity"
    assert humidity.native_value == 42
    assert humidity.native_unit_of_measurement == PERCENTAGE
    assert humidity.icon == "mdi:water-percent"
    assert humidity.state_class == SensorStateClass.MEASUREMENT
    assert humidity.device_info["identifiers"] == {(ALEXA_DOMAIN, "AIAQM1")}
    assert humidity.device_info["serial_number"] == "AIAQM1"

    assert pm10.translation_key is None
    assert pm10.name == "PM10"
    assert pm10.unique_id == "aq1_pm10"
    assert pm10.device_class == "pm10"
    assert pm10.icon == "mdi:blur"
    assert (
        pm10.native_unit_of_measurement
        == ALEXA_UNIT_CONVERSION["Alexa.Unit.Density.MicroGramsPerCubicMeter"]
    )

    assert custom.translation_key == "air_quality"
    assert custom.device_class is None
    assert custom.icon == "mdi:molecule"
    assert custom.unique_id == "aq1_custom"
    assert custom.native_unit_of_measurement is None
    with patch(
        "custom_components.alexa_media.sensor.parse_air_quality_from_coordinator",
        return_value=42,
    ):
        assert await create_air_quality_sensors(account_dict, entities) == []
    assert (
        account_dict["entities"]["sensor"]["AIAQM1"]["Air_Quality"][humidity.unique_id]
        is humidity
    )

    stored = account_dict["entities"]["sensor"]["AIAQM1"]["Air_Quality"]
    assert stored[humidity.unique_id] is humidity
    assert stored[pm10.unique_id] is pm10


def test_air_quality_sensor_device_info_variants_and_updates():
    coordinator = MagicMock()
    coordinator.data = {}

    with patch(
        "custom_components.alexa_media.sensor.parse_air_quality_from_coordinator",
        return_value=None,
    ):
        no_device = AirQualitySensor(
            coordinator,
            "aq",
            "AQM",
            None,
            "Alexa.AirQuality.Humidity",
            "1",
            "Alexa.Unit.Percent",
        )
        ident_only = AirQualitySensor(
            coordinator,
            "aq",
            "AQM",
            (ALEXA_DOMAIN, "AIAQM1"),
            "Alexa.AirQuality.Humidity",
            "1",
            "Alexa.Unit.Percent",
            device_serial=None,
        )

    assert no_device.device_info is None
    assert ident_only.device_info["identifiers"] == {(ALEXA_DOMAIN, "AIAQM1")}
    assert "serial_number" not in ident_only.device_info

    percent_sensor = AirQualitySensor(
        coordinator,
        "aq",
        "AQM",
        (ALEXA_DOMAIN, "AIAQM1"),
        "Alexa.AirQuality.Humidity",
        "1",
        "Alexa.Unit.Percent",
        device_serial="AIAQM1",
    )
    ppm_sensor = AirQualitySensor(
        coordinator,
        "aq",
        "AQM",
        (ALEXA_DOMAIN, "AIAQM1"),
        "Alexa.AirQuality.CarbonMonoxide",
        "2",
        "Alexa.Unit.PartsPerMillion",
        device_serial="AIAQM1",
    )
    assert percent_sensor.native_unit_of_measurement == PERCENTAGE
    assert ppm_sensor.native_unit_of_measurement == "ppm"

    readings = {"1": 55, "2": 7}

    def parse_reading(_coordinator, _entity_id, instance_id, debug=False):
        return readings[instance_id]

    with (
        patch(
            "custom_components.alexa_media.sensor.parse_air_quality_from_coordinator",
            side_effect=parse_reading,
        ) as parse,
        patch(
            "custom_components.alexa_media.sensor.CoordinatorEntity._handle_coordinator_update"
        ) as super_update,
    ):
        percent_sensor._handle_coordinator_update()
        super_update.assert_called_once()
        parse.assert_called_once_with(coordinator, "aq", "1", debug=False)
        assert percent_sensor.native_value == 55

        super_update.reset_mock()
        parse.reset_mock()
        ppm_sensor._handle_coordinator_update()
        super_update.assert_called_once()
        parse.assert_called_once_with(coordinator, "aq", "2", debug=False)

    assert percent_sensor.native_value == 55
    assert ppm_sensor.native_value == 7


def test_create_battery_sensors_skips_entities_without_battery():
    coordinator = MagicMock()
    account_dict = {"coordinator": coordinator, "entities": {"sensor": {}}}
    entities = [
        {"id": "contact1", "name": "Door", "battery_level": None},
        {"id": "contact2", "name": "Window", "battery_level": 87},
    ]
    with patch(
        "custom_components.alexa_media.sensor.parse_value_from_coordinator",
        return_value=87,
    ):
        sensors = create_battery_sensors(account_dict, entities)

    assert len(sensors) == 1
    sensor = sensors[0]
    assert sensor.alexa_entity_id == "contact2"
    assert sensor.unique_id == "contact2_battery"
    assert sensor.native_value == 87
    assert sensor.device_class == SensorDeviceClass.BATTERY
    assert sensor.state_class == SensorStateClass.MEASUREMENT
    assert sensor.native_unit_of_measurement == PERCENTAGE
    assert sensor.device_info["identifiers"] == {(ALEXA_DOMAIN, "contact2")}
    assert sensor.device_info["name"] == "Window"
    assert account_dict["entities"]["sensor"]["contact2"]["Battery"] is sensor
    with patch(
        "custom_components.alexa_media.sensor.parse_value_from_coordinator",
        return_value=87,
    ):
        assert create_battery_sensors(account_dict, entities) == []

    with (
        patch(
            "custom_components.alexa_media.sensor.parse_value_from_coordinator",
            return_value=64,
        ),
        patch(
            "custom_components.alexa_media.sensor.CoordinatorEntity._handle_coordinator_update"
        ) as super_update,
    ):
        sensor._handle_coordinator_update()

    assert sensor.native_value == 64
    super_update.assert_called_once()


async def test_account_authentication_sensor_states_and_subscription():
    entry = SimpleNamespace(entry_id="entry42")
    account = {
        "login_obj": SimpleNamespace(status={"login_successful": True}),
    }
    sensor = AlexaAccountAuthenticationSensor(account, entry)
    assert sensor.available is True
    assert sensor.native_value == "authenticated"
    assert sensor.unique_id == "entry42_account_authentication"
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert sensor.icon == "mdi:account-check"
    assert sensor.device_info["identifiers"] == {(ALEXA_DOMAIN, "account_entry42")}

    account["login_obj"] = SimpleNamespace(status={"login_successful": False})
    assert sensor.native_value == "not authenticated"
    account["login_obj"] = None
    assert sensor.native_value == "not authenticated"

    subscribed_account = {}
    subscribed = AlexaAccountAuthenticationSensor(subscribed_account, entry)
    await subscribed.async_added_to_hass()
    listeners = subscribed_account["authentication_listeners"]
    assert subscribed.async_write_ha_state in listeners
    subscribed._on_remove[0]()
    assert subscribed.async_write_ha_state not in listeners


def test_temperature_sensor_initialization_variants():
    coordinator = MagicMock()
    coordinator.data = {}

    with patch(
        "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
        return_value={"value": 72.5, "scale": "FAHRENHEIT"},
    ):
        echo = TemperatureSensor(
            coordinator,
            "temp1",
            "Living Room",
            (ALEXA_DOMAIN, "SERIAL1"),
            debug=True,
        )
        aqm = TemperatureSensor(
            coordinator,
            "temp2",
            "Office AQM",
            (ALEXA_DOMAIN, "AIAQM1"),
            device_serial="AIAQM1",
            debug=True,
        )
        detached = TemperatureSensor(
            coordinator,
            "temp3",
            "Detached",
            None,
        )

    assert echo.unique_id == "temp1_temperature"
    assert echo.device_class == SensorDeviceClass.TEMPERATURE
    assert echo.state_class == SensorStateClass.MEASUREMENT
    assert echo.native_value == 72.5
    assert echo.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    assert echo.device_info["identifiers"] == {(ALEXA_DOMAIN, "SERIAL1")}
    assert "serial_number" not in echo.device_info

    assert aqm.device_info["serial_number"] == "AIAQM1"
    assert aqm.device_info["manufacturer"] == "Amazon"
    assert aqm.device_info["model"] == "Indoor Air Quality Monitor"
    assert aqm.device_info["name"] == "Office AQM"
    assert detached.device_info is None
    assert detached.native_value == 72.5
    assert detached.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"value": 20, "scale": "CELSIUS"}, UnitOfTemperature.CELSIUS),
        ({"value": 68, "scale": "FAHRENHEIT"}, UnitOfTemperature.FAHRENHEIT),
        ({"value": 293, "scale": "KELVIN"}, UnitOfTemperature.KELVIN),
        ({"value": 20, "scale": "RANKINE"}, None),
        ({"value": 20}, None),
        (None, None),
    ],
)
def test_temperature_sensor_scale_conversion(value, expected):
    sensor = object.__new__(TemperatureSensor)
    sensor._debug = True
    assert sensor._get_temperature_scale(value) == expected


def test_temperature_sensor_debug_value_and_coordinator_update():
    coordinator = MagicMock()
    coordinator.data = {}
    with patch(
        "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
        return_value={"value": 20, "scale": "CELSIUS"},
    ):
        sensor = TemperatureSensor(
            coordinator,
            "temp1",
            "Living Room",
            (ALEXA_DOMAIN, "SERIAL1"),
            debug=True,
        )
    assert sensor._get_temperature_value({"value": 20, "scale": "CELSIUS"}) == 20

    with (
        patch(
            "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
            return_value={"value": 70, "scale": "FAHRENHEIT"},
        ),
        patch(
            "custom_components.alexa_media.sensor.CoordinatorEntity._handle_coordinator_update"
        ) as super_update,
    ):
        sensor._handle_coordinator_update()

    assert sensor.native_value == 70
    assert sensor.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    super_update.assert_called_once()


def test_notification_sensor_translation_key_property():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    if not hasattr(
        AlexaMediaNotificationSensor, "_unit_of_measurement_translation_key"
    ):
        pytest.skip("SensorEntity has no unit_of_measurement_translation_key")
    assert sensor._unit_of_measurement_translation_key is None


def test_coerce_datetime_invalid_and_unsupported_values():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    assert sensor._coerce_datetime("not-a-date") is None
    assert sensor._coerce_datetime(["not", "supported"]) is None
    with patch(
        "custom_components.alexa_media.sensor.dt.get_time_zone", return_value=None
    ):
        result = sensor._coerce_datetime(datetime.datetime(2024, 6, 1, 8, 0))
    assert result.tzinfo is LOCAL_TIMEZONE


def test_normalize_alarm_snooze_state_ignores_non_dict_payload():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    value = ("alarm", "not-a-dict")
    assert sensor._normalize_alarm_snooze_state(value) is value


def test_select_next_alarm_logs_skipped_past(caplog):
    sensor = AlarmSensor(_client(), {}, EMAIL, debug=True)
    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    past = now - datetime.timedelta(hours=1)
    future = now + datetime.timedelta(hours=1)
    past_item = ("past", {"id": "p", "status": "ON", "date_time": past})
    future_item = ("future", {"id": "f", "status": "ON", "date_time": future})
    sensor._active = [past_item, future_item]

    with caplog.at_level("DEBUG"):
        selected = sensor._select_next_alarm(now)

    assert selected is future_item[1]
    assert "skipped past notifications" in caplog.text


def test_process_raw_notifications_debug_and_scheduling():
    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    alarm_time = now + datetime.timedelta(hours=2)
    sensor = AlarmSensor(
        _client(),
        {
            "a1": {
                "id": "a1",
                "type": "Alarm",
                "status": "ON",
                "version": "1",
                "date_time": alarm_time,
            }
        },
        EMAIL,
        debug=True,
    )
    sensor.hass = MagicMock()

    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch(
            "custom_components.alexa_media.sensor.async_track_point_in_utc_time",
            return_value=MagicMock(),
        ) as track,
    ):
        sensor._process_raw_notifications()

    assert sensor.native_value == alarm_time
    assert sensor._next["id"] == "a1"
    assert sensor._status == "ON"
    assert sensor._version == "1"
    assert sensor._amz_id == "a1"
    assert sensor.extra_state_attributes["total_active"] == 1
    track.assert_called_once()
    args = track.call_args.args
    assert args[0] is sensor.hass
    assert args[2] == alarm_time


def test_process_raw_notifications_debug_without_notifications():
    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    sensor = AlarmSensor(_client(), {}, EMAIL, debug=True)
    sensor.hass = MagicMock()
    sensor._n_dict = {}

    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch("custom_components.alexa_media.sensor.async_track_point_in_utc_time"),
    ):
        sensor._process_raw_notifications()

    assert sensor._next is None
    assert sensor.native_value is None
    assert sensor._status == "OFF"
    assert sensor._version is None
    assert sensor._amz_id is None


def test_process_raw_notifications_tracks_dismissal_and_cancels_tracker():
    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.hass = MagicMock()
    sensor._amz_id = "a1"
    sensor._status = "ON"
    sensor._version = "1"
    sensor._tracker = MagicMock()
    sensor._n_dict = {
        "a1": {
            "id": "a1",
            "type": "Alarm",
            "status": "OFF",
            "version": "2",
            "date_time": now + datetime.timedelta(hours=1),
        }
    }

    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch(
            "custom_components.alexa_media.sensor.async_track_point_in_utc_time"
        ) as track,
    ):
        sensor._process_raw_notifications()

    assert sensor._dismissed == now.isoformat()
    sensor._tracker.assert_called_once()
    track.assert_not_called()


def test_trigger_event_without_event_uses_active_item():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.echo_next_alarm"
    sensor._attr_name = "Echo next alarm"
    sensor._active = [("id", {"id": "id"})]

    sensor._trigger_event(datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC))

    sensor.hass.bus.fire.assert_called_once()
    args = sensor.hass.bus.fire.call_args.args
    data = sensor.hass.bus.fire.call_args.kwargs["event_data"]
    assert args[0] == "alexa_media_notification_event"
    assert data["email"] == hide_email(EMAIL)
    assert data["device"] == {
        "name": "Echo next alarm",
        "entity_id": "sensor.echo_next_alarm",
    }
    assert data["event"] == ("id", {"id": "id"})


def test_fix_alarm_date_time_parses_timezone_old_format_and_errors(caplog):
    client = _client(timezone="UTC")
    sensor = AlarmSensor(client, {}, EMAIL)

    tz_value = ("a", {"date_time": "2024-06-01T08:00:00", "alarmTime": 0})
    result = sensor._fix_alarm_date_time(tz_value)
    assert result[1]["date_time"] == datetime.datetime(2024, 6, 1, 8, 0, tzinfo=UTC)

    old_value = (
        "old",
        {"date_time": "not-a-date", "alarmTime": 1717228800000},
    )
    with caplog.at_level("WARNING"):
        result = sensor._fix_alarm_date_time(old_value)
    assert result[1]["date_time"] == datetime.datetime.fromtimestamp(
        1717228800, tz=LOCAL_TIMEZONE
    )
    assert "old format alarm" in caplog.text

    client._timezone = "Invalid/Zone"
    bad_value = (
        "bad",
        {"date_time": "2024-06-01T08:00:00", "alarmTime": 0},
    )
    with caplog.at_level("WARNING"):
        result = sensor._fix_alarm_date_time(bad_value)
    assert result[1]["date_time"] == "2024-06-01T08:00:00"
    assert "erroneous data" in caplog.text

    existing = ("ok", {"date_time": datetime.datetime(2025, 1, 1, tzinfo=UTC)})
    assert sensor._fix_alarm_date_time(existing) is existing
    assert sensor._fix_alarm_date_time(None) is None
    timer = TimerSensor(client, {}, EMAIL)
    timer_value = ("t", {"remainingTime": 1000})
    assert timer._fix_alarm_date_time(timer_value) is timer_value


def test_update_recurring_alarm_numeric_values_and_snooze():
    sensor = ReminderSensor(_client(), {}, EMAIL)
    sensor._debug = True
    raw_ms = 1717228800500

    snoozed = (
        "r",
        {
            "status": "SNOOZED",
            "alarmTime": raw_ms,
            "type": "Reminder",
        },
    )
    result = sensor._update_recurring_alarm(snoozed)
    expected_ms = 1717228800000
    assert result[1]["alarmTime"] == expected_ms
    assert expected_ms != raw_ms

    exact = ("r", {"status": "SNOOZED", "alarmTime": expected_ms, "type": "Reminder"})
    result = sensor._update_recurring_alarm(exact)
    assert result[1]["alarmTime"] == expected_ms

    active = ("r", {"status": "ON", "alarmTime": raw_ms, "type": "Reminder"})
    result = sensor._update_recurring_alarm(active)
    assert result[1]["alarmTime"] == expected_ms


def test_update_recurring_alarm_rrule_data():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    trigger = datetime.datetime(2025, 6, 1, 8, 0, tzinfo=UTC)
    value = (
        "a",
        {
            "status": "ON",
            "date_time": datetime.datetime(2025, 5, 1, 8, 0, tzinfo=UTC),
            "type": "Alarm",
            "rRuleData": {"nextTriggerTimes": [trigger]},
        },
    )
    result = sensor._update_recurring_alarm(value)
    assert result[1]["date_time"] == trigger

    wednesday = datetime.datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
    future = datetime.datetime(2024, 1, 4, 9, 0, tzinfo=UTC)
    by_day = (
        "b",
        {
            "status": "ON",
            "date_time": wednesday,
            "type": "Alarm",
            "rRuleData": {"nextTriggerTimes": [], "byWeekDays": ["FR"]},
        },
    )
    with patch("custom_components.alexa_media.sensor.dt.now", return_value=future):
        result = sensor._update_recurring_alarm(by_day)
    assert result[1]["date_time"] == datetime.datetime(2024, 1, 5, 8, 0, tzinfo=UTC)


def test_round_time_truncates_microseconds():
    value = datetime.datetime(2025, 1, 1, 12, 0, 5, 999999, tzinfo=UTC)
    rounded = AlexaMediaNotificationSensor._round_time(value)
    assert rounded == datetime.datetime(2025, 1, 1, 12, 0, 5, tzinfo=UTC)


async def test_async_added_to_hass_and_will_remove_cleanup():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.hass = MagicMock()
    sensor._process_raw_notifications = MagicMock()
    sensor.async_update = AsyncMock()
    unsub = MagicMock()

    with (
        patch.object(
            AlexaMediaNotificationSensor,
            "enabled",
            new_callable=PropertyMock,
            return_value=False,
        ),
    ):
        await sensor.async_added_to_hass()
        sensor._process_raw_notifications.assert_not_called()

    with (
        patch.object(
            AlexaMediaNotificationSensor,
            "enabled",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch(
            "custom_components.alexa_media.sensor.async_dispatcher_connect",
            return_value=unsub,
        ) as connect,
    ):
        await sensor.async_added_to_hass()

    sensor._process_raw_notifications.assert_called_once()
    connect.assert_called_once()
    args = connect.call_args.args
    assert args[0] is sensor.hass
    assert args[1] == f"alexa_media_{hide_email(EMAIL)}"[0:32]
    assert args[2] == sensor._handle_event
    assert sensor._listener is unsub
    sensor.async_update.assert_awaited_once()

    sensor._tracker = MagicMock()
    await sensor.async_will_remove_from_hass()
    unsub.assert_called_once()
    sensor._tracker.assert_called_once()


def test_handle_event_refresh_and_update_branches():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.schedule_update_ha_state = MagicMock()

    sensor._handle_event({"notifications_refreshed": True})
    sensor.schedule_update_ha_state.assert_called_once_with(True)

    sensor.schedule_update_ha_state.reset_mock()
    sensor._handle_event(
        {"notification_update": {"dopplerId": {"deviceSerialNumber": "OTHER"}}}
    )
    sensor.schedule_update_ha_state.assert_not_called()
    sensor._handle_event(
        {"notification_update": {"dopplerId": {"deviceSerialNumber": "SERIAL123"}}}
    )
    sensor.schedule_update_ha_state.assert_called_once_with(True)

    sensor.schedule_update_ha_state.reset_mock()
    sensor._handle_event({"push_activity": {"key": {"serialNumber": "OTHER"}}})
    sensor.schedule_update_ha_state.assert_not_called()
    sensor._handle_event({"push_activity": {"key": {"serialNumber": "SERIAL123"}}})
    sensor.schedule_update_ha_state.assert_called_once_with(True)

    sensor.schedule_update_ha_state.reset_mock()
    with patch.object(
        AlexaMediaNotificationSensor,
        "enabled",
        new_callable=PropertyMock,
        return_value=False,
    ):
        sensor._handle_event({"notifications_refreshed": True})
    sensor.schedule_update_ha_state.assert_not_called()


def test_hidden_property():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    with patch.object(
        AlexaMediaNotificationSensor,
        "state",
        new_callable=PropertyMock,
        return_value=None,
    ):
        assert sensor.hidden is True
    with patch.object(
        AlexaMediaNotificationSensor,
        "state",
        new_callable=PropertyMock,
        return_value="2025-01-01T00:00:00+00:00",
    ):
        assert sensor.hidden is False


async def test_async_update_disabled_and_notifications_none():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.hass = MagicMock()
    with (
        patch.object(
            AlexaMediaNotificationSensor,
            "enabled",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch("custom_components.alexa_media.sensor.get_account") as get_account,
    ):
        await sensor.async_update()
    get_account.assert_not_called()

    sensor._process_raw_notifications = MagicMock()
    sensor.schedule_update_ha_state = MagicMock(
        side_effect=NoEntitySpecifiedError("not added")
    )
    sensor._timestamp = "stale"
    sensor._n_dict = {"stale": True}
    with patch(
        "custom_components.alexa_media.sensor.get_account",
        return_value={"notifications": None},
    ) as get_account:
        await sensor.async_update()

    get_account.assert_called_once_with(sensor.hass, EMAIL, "amazon.com")
    assert sensor._timestamp is None
    assert sensor._n_dict is None
    sensor._process_raw_notifications.assert_called_once()
    sensor.schedule_update_ha_state.assert_called_once()


async def test_async_update_normal_path_reads_device_notifications():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    sensor.hass = MagicMock()
    sensor._process_raw_notifications = MagicMock()
    sensor.schedule_update_ha_state = MagicMock(
        side_effect=NoEntitySpecifiedError("not added")
    )
    timestamp = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    alarm_payload = {"id": "a1", "status": "ON"}
    notifications = {
        "process_timestamp": timestamp,
        "SERIAL123": {"Alarm": alarm_payload},
    }
    with patch(
        "custom_components.alexa_media.sensor.get_account",
        return_value={"notifications": notifications},
    ):
        await sensor.async_update()

    assert sensor._timestamp is timestamp
    assert sensor._n_dict == alarm_payload
    sensor._process_raw_notifications.assert_called_once()
    sensor.schedule_update_ha_state.assert_called_once()


def test_extra_state_attributes_empty_and_alarm_legacy():
    sensor = AlarmSensor(_client(), {}, EMAIL)
    assert sensor.extra_state_attributes == {
        "recurrence": None,
        "process_timestamp": None,
        "prior_value": None,
        "total_active": 0,
        "total_all": 0,
        "status": None,
        "dismissed": None,
    }

    date_time = datetime.datetime(2025, 1, 2, 7, 30, tzinfo=UTC)
    sensor._all = [
        ("empty", {}),
        (
            "s",
            {
                "id": "s",
                "date_time": "2025-01-01T07:30:00+00:00",
                "alarmLabel": "String Alarm",
                "status": "ON",
                "type": "Alarm",
                "version": "3",
                "lastUpdatedDate": "updated",
            },
        ),
        (
            "d",
            {
                "id": "d",
                "date_time": date_time,
                "alarmLabel": "Datetime Alarm",
                "recurringPattern": "P1D",
            },
        ),
    ]
    sensor._active = [sensor._all[2]]
    attrs = sensor.extra_state_attributes

    assert attrs["total_all"] == 3
    assert attrs["total_active"] == 1
    assert attrs["brief"]["all"][0] == {}
    string_entry = attrs["brief"]["all"][1]
    assert string_entry["label"] == "String Alarm"
    assert string_entry["date_time"] == "2025-01-01T07:30:00+00:00"
    assert string_entry["days"] == []
    datetime_entry = attrs["brief"]["all"][2]
    assert (
        datetime.datetime.fromisoformat(datetime_entry["date_time"]).tzinfo is not None
    )
    assert datetime_entry["days"] == [
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
        "sat",
        "sun",
    ]
    assert attrs["alarm"] == "Datetime Alarm"
    assert attrs["sorted_active"] == [sensor._all[2][1]]
    assert attrs["sorted_all"] == [v for _, v in sensor._all]


def test_timer_reminder_properties_and_attributes():
    timer = TimerSensor(_client(), {}, EMAIL)
    assert timer.timer is None
    assert timer.paused is None
    assert timer.icon == "mdi:timer-outline"
    assert timer.extra_state_attributes["timer"] is None

    timer._next = {"status": "PAUSED", "timerLabel": "Tea"}
    assert timer.paused is True
    assert timer.icon == "mdi:timer-off-outline"
    assert timer.timer == "Tea"
    assert timer.extra_state_attributes["timer"] == "Tea"

    reminder = ReminderSensor(_client(), {}, EMAIL)
    assert reminder.reminder is None
    assert reminder.extra_state_attributes["reminder"] is None

    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    alarm_ms = int((now + datetime.timedelta(hours=1)).timestamp() * 1000)
    reminder = ReminderSensor(
        _client(),
        {
            "r1": {
                "id": "r1",
                "status": "ON",
                "alarmTime": alarm_ms,
                "reminderLabel": "Meds",
                "reminderSubLabel": "Take",
                "version": "1",
            }
        },
        EMAIL,
    )
    reminder.hass = MagicMock()
    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch("custom_components.alexa_media.sensor.async_track_point_in_utc_time"),
    ):
        reminder._process_raw_notifications()

    assert reminder.native_value == ha_dt.as_local(
        datetime.datetime.fromtimestamp(alarm_ms / 1000, tz=LOCAL_TIMEZONE)
    )
    assert reminder.reminder == "Meds"
    attrs = reminder.extra_state_attributes
    assert attrs["reminder"] == "Meds"
    assert attrs["reminder_sub_label"] == "Take"
    assert attrs["brief"]["active"][0]["label"] == "Meds"


def test_timer_process_state_and_attributes():
    now = datetime.datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    sensor = TimerSensor(
        _client(),
        {
            "t1": {
                "id": "t1",
                "status": "ON",
                "remainingTime": 60000,
                "timerLabel": "Pizza",
                "version": "1",
            }
        },
        EMAIL,
    )
    sensor.hass = MagicMock()
    sensor._timestamp = now

    with (
        patch("custom_components.alexa_media.sensor.dt.now", return_value=now),
        patch("custom_components.alexa_media.sensor.async_track_point_in_utc_time"),
    ):
        sensor._process_raw_notifications()

    expected = ha_dt.as_local(now + datetime.timedelta(seconds=60))
    assert sensor.native_value == expected
    assert sensor.timer == "Pizza"
    assert sensor.paused is False
    assert sensor.icon == "mdi:timer-outline"
    assert sensor.extra_state_attributes["timer"] == "Pizza"
    assert sensor._status == "ON"


async def test_sensor_setup_failure_rolls_back_new_sensor_maps():
    """Rejected sensor submissions restore the previous runtime sensor maps."""
    hass = MagicMock()
    coordinator = MagicMock()
    existing = MagicMock()
    account_dict = {
        "devices": {
            "media_player": {},
            "binary_sensor": [{"id": "contact1", "name": "Door", "battery_level": 80}],
        },
        "entities": {
            "media_player": {},
            "sensor": {"OLD": {"Air_Quality": {"uid": existing}}},
        },
        "options": {CONF_EXTENDED_ENTITY_DISCOVERY: True},
        "coordinator": coordinator,
    }
    with (
        patch(
            "custom_components.alexa_media.sensor.get_account",
            return_value=account_dict,
        ),
        patch(
            "custom_components.alexa_media.sensor.add_devices",
            AsyncMock(return_value=False),
        ),
    ):
        assert await async_setup_platform(hass, {"email": EMAIL}, MagicMock()) is False

    assert account_dict["entities"]["sensor"] == {
        "OLD": {"Air_Quality": {"uid": existing}}
    }
    assert _snapshot_sensor_entries(None) is None


async def test_temperature_sensor_skips_retired_echo_but_keeps_others():
    """A retired Echo row is skipped while standalone and AIAQM rows remain."""
    account_dict = {
        "coordinator": MagicMock(),
        "entities": {"sensor": {}, "media_player": {}},
        "retired_echo_serials": {"RETIRED"},
    }
    entities = [
        {"id": "retired", "name": "Retired", "device_serial": "RETIRED"},
        {"id": "standalone", "name": "Standalone", "device_serial": "STANDALONE"},
        {
            "id": "aqm",
            "name": "AQM",
            "device_serial": "AQM-SERIAL",
            "is_aiaqm": True,
        },
    ]
    with patch(
        "custom_components.alexa_media.sensor.parse_temperature_from_coordinator",
        return_value={"value": 20, "scale": "CELSIUS"},
    ):
        sensors = await create_temperature_sensors(account_dict, entities)
    assert {sensor.alexa_entity_id for sensor in sensors} == {"standalone", "aqm"}
    assert "RETIRED" not in account_dict["entities"]["sensor"]
