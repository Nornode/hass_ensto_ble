"""Unit tests for Phase 2 Coordinator-based data model in v1.0.0."""
from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock, MagicMock

import tests.mocks  # noqa: F401
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.hass_ensto_ble.binary_sensor import (
    EnstoBoostBinarySensor,
    EnstoHeatingBinarySensor,
    EnstoProblemBinarySensor,
)
from custom_components.hass_ensto_ble.data_coordinator import EnstoDataUpdateCoordinator
from custom_components.hass_ensto_ble.datetime import EnstoVacationDateTimeEntity
from custom_components.hass_ensto_ble.ensto_thermostat_manager import EnstoThermostatManager
from custom_components.hass_ensto_ble.number import (
    EnstoBoostDurationNumber,
    EnstoBoostPowerOffsetNumber,
    EnstoEnergyUnitPriceNumber,
    EnstoFloorAreaNumber,
    EnstoFloorLimitNumber,
    EnstoHeatingPowerNumber,
    EnstoLedBrightnessNumber,
    EnstoPowerControlCycleNumber,
    EnstoRoomSensorCalibrationNumber,
)
from custom_components.hass_ensto_ble.select import EnstoFloorSensorSelect, EnstoHeatingModeSelect
from custom_components.hass_ensto_ble.sensor import (
    EnstoCurrentPowerSensor,
    EnstoModeSensor,
    EnstoTemperatureSensor,
)
from custom_components.hass_ensto_ble.switch import (
    EnstoAdaptiveTempSwitch,
    EnstoBoostSwitch,
    EnstoChildLockSwitch,
)


class TestPhase2Coordinator(unittest.IsolatedAsyncioTestCase):
    """Test coordinator and zero-poll entity behaviors."""

    async def asyncSetUp(self):
        self.hass = MagicMock()
        self.manager = EnstoThermostatManager(self.hass, "AA:BB:CC:DD:EE:FF")
        self.mock_client = MagicMock()
        self.mock_client.is_connected = True
        self.manager.client = self.mock_client
        self.manager._authenticated = True
        self.coordinator = EnstoDataUpdateCoordinator(self.hass, self.manager)
        self.manager.coordinator = self.coordinator

    async def test_coordinator_fetch_success(self):
        """Test coordinator fetches real-time packet and updates data."""
        sample_real_time_data = {
            "target_temperature": 21.5,
            "room_temperature": 20.0,
            "floor_temperature": 22.0,
            "relay_active": True,
            "active_mode": "Manual",
            "heating_mode": "Floor",
            "boost_enabled": False,
            "boost_setpoint_minutes": 60,
            "boost_remaining_minutes": 0,
            "alarm_code": 0,
            "active_alarms": [],
        }
        self.manager.ensure_connection = AsyncMock()
        self.manager._ble_read_split = AsyncMock(return_value=b"dummy_bytes")
        self.manager.parse_real_time_indication = MagicMock(return_value=sample_real_time_data)
        self.manager.async_refresh_config_cache = AsyncMock()
        self.manager.restore_bt_external_control_if_reset = AsyncMock(return_value=False)
        self.manager.read_date_and_time = AsyncMock(return_value=None)

        await self.coordinator.async_refresh()

        self.assertTrue(self.coordinator.last_update_success)
        self.assertEqual(self.coordinator.data["target_temperature"], 21.5)
        self.assertEqual(self.coordinator.data["floor_temperature"], 22.0)
        self.assertTrue(self.coordinator.data["relay_active"])
        self.assertEqual(self.coordinator.data["heating_mode"], "Floor")

    async def test_coordinator_raises_update_failed_on_read_failure(self):
        """Test coordinator raises UpdateFailed when BLE read fails."""
        self.manager.ensure_connection = AsyncMock()
        self.manager._ble_read_split = AsyncMock(return_value=None)

        with self.assertRaises(UpdateFailed):
            await self.coordinator._async_update_data()

    async def test_coordinator_entities_read_live_data_without_polling(self):
        """Test coordinator entities do not poll and read directly from coordinator.data."""
        self.coordinator.data = {
            "target_temperature": 22.5,
            "floor_temperature": 21.0,
            "relay_active": True,
            "boost_enabled": True,
            "heating_mode": "Floor",
            "active_mode": "Schedule",
            "alarm_code": 0x0020,
            "active_alarms": ["Floor sensor missing"],
        }
        self.manager.config_data["heating_power"] = {"heating_power": 1500}

        target_sensor = EnstoTemperatureSensor(self.coordinator, self.manager, "target")
        floor_sensor = EnstoTemperatureSensor(self.coordinator, self.manager, "floor")
        active_mode_sensor = EnstoModeSensor(self.coordinator, self.manager, "active")
        power_sensor = EnstoCurrentPowerSensor(self.coordinator, self.manager)
        heating_bin = EnstoHeatingBinarySensor(self.coordinator, self.manager)
        boost_bin = EnstoBoostBinarySensor(self.coordinator, self.manager)
        problem_bin = EnstoProblemBinarySensor(self.coordinator, self.manager)
        boost_switch = EnstoBoostSwitch(self.coordinator, self.manager)
        mode_select = EnstoHeatingModeSelect(self.coordinator, self.manager)

        for ent in (
            target_sensor,
            floor_sensor,
            active_mode_sensor,
            power_sensor,
            heating_bin,
            boost_bin,
            problem_bin,
            boost_switch,
            mode_select,
        ):
            self.assertFalse(ent.should_poll)

        self.assertEqual(target_sensor.native_value, 22.5)
        self.assertEqual(floor_sensor.native_value, 21.0)
        self.assertEqual(active_mode_sensor.native_value, "Schedule")
        self.assertEqual(power_sensor.native_value, 1500)
        self.assertTrue(heating_bin.is_on)
        self.assertTrue(boost_bin.is_on)
        self.assertTrue(problem_bin.is_on)
        self.assertTrue(boost_switch.is_on)
        self.assertEqual(mode_select.current_option, "Floor")

        # Proportional output_power (FW 1.7+) scales Current power
        self.coordinator.data["output_power"] = 40
        self.assertEqual(power_sensor.native_value, 600.0)

        # When relay is off, current power is 0
        self.coordinator.data["relay_active"] = False
        self.assertEqual(power_sensor.native_value, 0)

    async def test_mode_dependent_entities_use_coordinator_mode(self):
        """Test mode-dependent entities compute availability from coordinator data."""
        floor_limit_low = EnstoFloorLimitNumber(self.manager, "low")
        boost_power_offset = EnstoBoostPowerOffsetNumber(self.manager)

        self.coordinator.data = {"heating_mode": "Floor"}
        self.assertFalse(floor_limit_low.available)
        self.assertFalse(boost_power_offset.available)

        self.coordinator.data = {"heating_mode": "Combination"}
        self.assertTrue(floor_limit_low.available)
        self.assertFalse(boost_power_offset.available)

        self.coordinator.data = {"heating_mode": "Power"}
        self.assertFalse(floor_limit_low.available)
        self.assertTrue(boost_power_offset.available)

    async def test_config_entity_reads_cache_and_requests_refresh_on_write(self):
        """Test config numbers read cached settings and request coordinator refresh after write."""
        self.manager.config_data["boost"] = {
            "enabled": False,
            "offset_degrees": 2.0,
            "offset_percentage": 0,
            "setpoint_minutes": 60,
        }
        self.manager.write_boost = AsyncMock(return_value=True)
        self.coordinator.async_request_refresh = AsyncMock()

        duration_num = EnstoBoostDurationNumber(self.manager)
        duration_num.async_write_ha_state = MagicMock()
        self.assertFalse(duration_num.should_poll)
        self.assertEqual(duration_num.native_value, 60)

        await duration_num.async_set_native_value(90)

        self.assertEqual(self.manager.config_data["boost"]["setpoint_minutes"], 90)
        self.manager.write_boost.assert_awaited_once_with(
            enabled=False,
            offset_degrees=2.0,
            offset_percentage=0,
            duration_minutes=90,
        )
        self.coordinator.async_request_refresh.assert_awaited_once()

    async def test_async_refresh_config_cache_populates_all_entities(self):
        """Test async_refresh_config_cache populates v1.0.0 entities."""
        self.manager.model_number = "ECO16BT"
        self.manager.sw_version = "1.14.0;1.0.0;0"
        self.manager.read_boost = AsyncMock(
            return_value={
                "enabled": False,
                "offset_degrees": 2.0,
                "offset_percentage": 0,
                "setpoint_minutes": 60,
            }
        )
        self.manager.read_heating_mode = AsyncMock(
            return_value={"mode_number": 3, "mode_name": "Combination"}
        )
        self.manager.read_power_control_cycle = AsyncMock(return_value=45)
        self.manager.read_adaptive_temp_control = AsyncMock(return_value={"enabled": False})
        self.manager.read_daylight_saving = AsyncMock(
            return_value={"enabled": True, "timezone_offset": 120}
        )
        self.manager.read_room_sensor_calibration = AsyncMock(
            return_value={"calibration_value": -1.5, "has_setpoint_limits": False}
        )
        self.manager.read_heating_power = AsyncMock(return_value={"heating_power": 1200})
        self.manager.read_floor_area = AsyncMock(return_value={"floor_area": 14.5})
        self.manager.read_energy_unit = AsyncMock(return_value={"currency_code": 1, "price": 0.18})
        v_from = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
        v_to = datetime(2026, 7, 10, 10, 0, tzinfo=timezone.utc)
        self.manager.read_vacation_time = AsyncMock(
            return_value={
                "time_from": v_from,
                "time_to": v_to,
                "offset_temperature": -3.0,
                "offset_percentage": 0,
                "enabled": False,
            }
        )
        self.manager.read_calendar_mode = AsyncMock(return_value={"enabled": True})
        self.manager.read_led_brightness = AsyncMock(
            return_value={"red": 25, "green": 30, "blue": 10}
        )
        self.manager.read_child_lock = AsyncMock(return_value={"enabled": True, "pin": 1234})
        self.manager.read_floor_limits = AsyncMock(
            return_value={"low_value": 15.0, "high_value": 28.0}
        )
        self.manager.read_floor_sensor_config = AsyncMock(
            return_value={"sensor_type": 2, "offset": -0.3}
        )
        self.manager.read_external_control = AsyncMock(
            return_value={"flags_bt": 0, "bt_mode_name": "Off"}
        )

        await self.manager.async_refresh_config_cache()

        adaptive_sw = EnstoAdaptiveTempSwitch(self.manager)
        lock_sw = EnstoChildLockSwitch(self.manager)
        cycle_num = EnstoPowerControlCycleNumber(self.manager)
        led_red = EnstoLedBrightnessNumber(self.manager, "red")
        calib_num = EnstoRoomSensorCalibrationNumber(self.manager)
        power_num = EnstoHeatingPowerNumber(self.manager)
        price_num = EnstoEnergyUnitPriceNumber(self.manager, 1)
        area_num = EnstoFloorAreaNumber(self.manager)
        floor_sel = EnstoFloorSensorSelect(self.manager)
        vac_start = EnstoVacationDateTimeEntity(self.manager, "start")

        self.assertFalse(adaptive_sw.is_on)
        self.assertTrue(lock_sw.is_on)
        self.assertEqual(cycle_num.native_value, 45)
        self.assertEqual(led_red.native_value, 25)
        self.assertEqual(calib_num.native_value, -1.5)
        self.assertEqual(power_num.native_value, 1200)
        self.assertEqual(price_num.native_value, 0.18)
        self.assertEqual(area_num.native_value, 14.5)
        self.assertEqual(floor_sel.current_option, "10 kΩ")
        self.assertEqual(vac_start.native_value, v_from)


if __name__ == "__main__":
    unittest.main()
