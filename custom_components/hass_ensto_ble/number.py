"""Support for Ensto BLE number controls (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.const import PERCENTAGE, UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry, get_entry_currency
from .base_entity import EnstoConfigEntity
from .const import (
    CURRENCY_SYMBOLS,
    DEFAULT_KEEPALIVE_SECONDS,
    DOMAIN,
    EXT_MODE_ABSOLUTE,
    EXT_MODE_RELATIVE,
    HEATING_MODE_COMBINATION,
    HEATING_MODE_FLOOR,
    HEATING_MODE_POWER,
    HEATING_MODE_ROOM,
    MODE_NAME_TO_NUMBER,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up number controls from a config entry."""
    manager = entry.runtime_data
    currency = get_entry_currency(entry)
    profile = manager.model_profile

    entities: list[NumberEntity] = [
        EnstoBoostDurationNumber(manager),
        EnstoBoostOffsetNumber(manager),
        EnstoBoostPowerOffsetNumber(manager),
        EnstoPowerControlCycleNumber(manager),
        EnstoHeatingPowerNumber(manager),
        EnstoFloorAreaNumber(manager),
        EnstoEnergyUnitPriceNumber(manager, currency),
        EnstoVacationTempOffsetNumber(manager),
        EnstoVacationPowerOffsetNumber(manager),
        EnstoLedBrightnessNumber(manager, "red"),
        EnstoLedBrightnessNumber(manager, "green"),
        EnstoLedBrightnessNumber(manager, "blue"),
    ]

    if profile.has_room_sensor:
        entities.append(EnstoRoomSensorCalibrationNumber(manager))

    if profile.has_floor_sensor:
        entities.append(EnstoFloorSensorCalibrationNumber(manager))

    if profile.has_floor_limits:
        entities.extend(
            [
                EnstoFloorLimitNumber(manager, "low"),
                EnstoFloorLimitNumber(manager, "high"),
            ]
        )

    # Per-mode Setpoint Limits (18-byte calibration characteristic, disabled by default)
    cal = manager.config_data.get("calibration_and_limits")
    if isinstance(cal, dict) and cal.get("has_setpoint_limits"):
        mode_defs = [
            (HEATING_MODE_FLOOR, "floor", "Floor", 5.0, 48.0, 7.0, 50.0, UnitOfTemperature.CELSIUS),
            (
                HEATING_MODE_ROOM,
                "room",
                "Room",
                5.0,
                profile.room_max_c - 2.0,
                7.0,
                profile.room_max_c,
                UnitOfTemperature.CELSIUS,
            ),
            (
                HEATING_MODE_COMBINATION,
                "combination",
                "Combination",
                5.0,
                33.0,
                7.0,
                35.0,
                UnitOfTemperature.CELSIUS,
            ),
            (HEATING_MODE_POWER, "power", "Power", 0.0, 98.0, 2.0, 100.0, PERCENTAGE),
        ]
        supported = set(manager.get_supported_heating_modes())
        for mode_id, key, label, min_lo, min_hi, max_lo, max_hi, unit in mode_defs:
            if mode_id in supported:
                entities.extend(
                    [
                        EnstoSetpointLimitNumber(
                            manager, key, "min", f"{label} setpoint min", min_lo, min_hi, unit
                        ),
                        EnstoSetpointLimitNumber(
                            manager, key, "max", f"{label} setpoint max", max_lo, max_hi, unit
                        ),
                    ]
                )

    # Bluetooth (RAM) & Wired IO (Flash, disabled by default) External Control numbers
    if manager.supports_external_control():
        entities.extend(
            [
                EnstoExternalControlTemperatureNumber(manager),
                EnstoExternalControlPowerNumber(manager),
                EnstoExternalControlOffsetNumber(manager),
                EnstoExternalControlPowerOffsetNumber(manager),
                EnstoIoExternalControlPowerNumber(manager),
                EnstoIoExternalControlOffsetNumber(manager),
                EnstoIoExternalControlPowerOffsetNumber(manager),
            ]
        )
        if profile.has_floor_sensor:
            entities.append(EnstoIoExternalControlTemperatureNumber(manager, "floor"))
        if profile.has_room_sensor:
            entities.append(EnstoIoExternalControlTemperatureNumber(manager, "room"))
    else:
        ent_reg = entity_registry.async_get(hass)
        formatted_mac = dr.format_mac(manager.mac_address)
        for suffix in (
            "external_control_temperature",
            "external_control_power",
            "external_control_offset",
            "external_control_power_offset",
            "io_external_control_floor_temperature",
            "io_external_control_room_temperature",
            "io_external_control_power",
            "io_external_control_offset",
            "io_external_control_power_offset",
        ):
            eid = ent_reg.async_get_entity_id("number", DOMAIN, f"{formatted_mac}_{suffix}")
            if eid:
                ent_reg.async_remove(eid)

    async_add_entities(entities, False)


class EnstoBoostDurationNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for controlling boost duration."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Boost duration"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_boost_duration"
        self._attr_native_min_value = 0
        self._attr_native_max_value = 180
        self._attr_native_step = 5
        self._attr_native_unit_of_measurement = "min"
        self._attr_mode = "box"

    @property
    def native_value(self) -> float | None:
        boost = self._manager.config_data.get("boost")
        return boost.get("setpoint_minutes") if boost else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("boost") or await self._manager.read_boost()
                )
                if settings:
                    await self._manager.write_boost(
                        enabled=settings.get("enabled", False),
                        offset_degrees=settings.get("offset_degrees", 0.0),
                        offset_percentage=settings.get("offset_percentage", 0),
                        duration_minutes=int(value),
                    )
                    settings["setpoint_minutes"] = int(value)
                    self._manager.config_data["boost"] = settings
                    self.async_write_ha_state()
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set boost duration: %s", err)


class EnstoBoostOffsetNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for controlling boost temperature offset."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Boost temperature offset"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_boost_temp_offset"
        self._attr_native_min_value = -20
        self._attr_native_max_value = 20
        self._attr_native_step = 0.5
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._manager.coordinator and self._manager.coordinator.data:
            return self._manager.coordinator.data.get("heating_mode") != "Power"
        return True

    @property
    def native_value(self) -> float | None:
        boost = self._manager.config_data.get("boost")
        return boost.get("offset_degrees") if boost else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("boost") or await self._manager.read_boost()
                )
                if settings:
                    await self._manager.write_boost(
                        enabled=settings.get("enabled", False),
                        offset_degrees=value,
                        offset_percentage=settings.get("offset_percentage", 0),
                        duration_minutes=settings.get("setpoint_minutes", 60),
                    )
                    settings["offset_degrees"] = value
                    self._manager.config_data["boost"] = settings
                    self.async_write_ha_state()
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set boost temperature offset: %s", err)


class EnstoBoostPowerOffsetNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for controlling boost power offset percentage."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Boost power offset"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_boost_power_offset"
        self._attr_native_min_value = -100
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_mode = "box"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._manager.coordinator and self._manager.coordinator.data:
            return self._manager.coordinator.data.get("heating_mode") == "Power"
        return False

    @property
    def native_value(self) -> float | None:
        boost = self._manager.config_data.get("boost")
        return boost.get("offset_percentage") if boost else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("boost") or await self._manager.read_boost()
                )
                if settings:
                    await self._manager.write_boost(
                        enabled=settings.get("enabled", False),
                        offset_degrees=settings.get("offset_degrees", 0.0),
                        offset_percentage=int(value),
                        duration_minutes=settings.get("setpoint_minutes", 60),
                    )
                    settings["offset_percentage"] = int(value)
                    self._manager.config_data["boost"] = settings
                    self.async_write_ha_state()
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set boost power offset: %s", err)


class EnstoPowerControlCycleNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for Power Control Cycle length in minutes (30-180 min, Section 9.4)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-cog-outline"

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Power control cycle"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_power_control_cycle"
        self._attr_native_min_value = 30
        self._attr_native_max_value = 180
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = "min"
        self._attr_mode = "box"

    @property
    def native_value(self) -> float | None:
        val = self._manager.config_data.get("power_control_cycle")
        return int(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        minutes = int(round(value))
        try:
            async with self._action_session():
                ok = await self._manager.write_power_control_cycle(minutes)
                if ok:
                    self._manager.config_data["power_control_cycle"] = minutes
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set power control cycle: %s", err)


class EnstoFloorLimitNumber(EnstoConfigEntity, NumberEntity):
    """Control Combination-mode floor temperature limits (ECO16BT, Section 9.4)."""

    def __init__(self, manager, limit_type: str) -> None:
        super().__init__(manager)
        self._limit_type = limit_type
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_native_step = 0.5
        self._attr_mode = "box"

        if limit_type == "low":
            self._attr_name = "Floor temperature min"
            self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_floor_temp_min"
            self._attr_native_min_value = 5
            self._attr_native_max_value = 42
        else:
            self._attr_name = "Floor temperature max"
            self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_floor_temp_max"
            self._attr_native_min_value = 13
            self._attr_native_max_value = 50

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._manager.coordinator and self._manager.coordinator.data:
            return self._manager.coordinator.data.get("heating_mode") == "Combination"
        return False

    @property
    def native_value(self) -> float | None:
        limits = self._manager.config_data.get("floor_limits")
        if limits:
            return limits.get("low_value" if self._limit_type == "low" else "high_value")
        return None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                limits = (
                    self._manager.config_data.get("floor_limits")
                    or await self._manager.read_floor_limits()
                )
                if limits:
                    if self._limit_type == "low":
                        ok = await self._manager.write_floor_limits(value, limits["high_value"])
                        if ok:
                            limits["low_value"] = value
                    else:
                        ok = await self._manager.write_floor_limits(limits["low_value"], value)
                        if ok:
                            limits["high_value"] = value
                    if ok:
                        self._manager.config_data["floor_limits"] = limits
                        self.async_write_ha_state()
            if limits and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set floor temperature limit: %s", err)


class EnstoRoomSensorCalibrationNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for room sensor temperature calibration (-5.0..+5.0 °C, Section 9.4)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Room sensor calibration"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_room_sensor_calibration"
        )
        self._attr_native_min_value = -5.0
        self._attr_native_max_value = 5.0
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"

    @property
    def native_value(self) -> float | None:
        return self._manager.config_data.get("calibration")

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_room_sensor_calibration(value)
                if success:
                    self._manager.config_data["calibration"] = value
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set room sensor calibration: %s", err)


class EnstoFloorSensorCalibrationNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for NTC floor sensor calibration offset (-5.0..+5.0 °C, Section 9.4)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Floor sensor calibration"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_floor_sensor_calibration"
        )
        self._attr_native_min_value = -5.0
        self._attr_native_max_value = 5.0
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"

    @property
    def native_value(self) -> float | None:
        fs = self._manager.config_data.get("floor_sensor_type")
        if isinstance(fs, dict) and fs.get("offset") is not None:
            return float(fs["offset"])
        return None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                ok = await self._manager.write_floor_sensor_offset(value)
                if ok:
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set floor sensor calibration: %s", err)


class EnstoSetpointLimitNumber(EnstoConfigEntity, NumberEntity):
    """Per-mode minimum/maximum setpoint limit control (18-byte calibration, Section 9.4)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_mode = "box"

    def __init__(
        self,
        manager,
        mode_key: str,
        bound: str,
        name: str,
        min_val: float,
        max_val: float,
        unit: str,
    ) -> None:
        super().__init__(manager)
        self._mode_key = mode_key
        self._bound = bound
        self._attr_name = name
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_setpoint_limit_{mode_key}_{bound}"
        )
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = 1.0 if mode_key == "power" else 0.5
        self._attr_native_unit_of_measurement = unit
        if unit == UnitOfTemperature.CELSIUS:
            self._attr_device_class = NumberDeviceClass.TEMPERATURE

    @property
    def native_value(self) -> float | None:
        cal = self._manager.config_data.get("calibration_and_limits")
        if isinstance(cal, dict):
            lim = (cal.get("limits") or {}).get(self._mode_key)
            if isinstance(lim, dict):
                return lim.get(self._bound)
        return None

    async def async_set_native_value(self, value: float) -> None:
        kwargs = {"min_val": value} if self._bound == "min" else {"max_val": value}
        async with self._action_session():
            ok = await self._manager.write_setpoint_limit(self._mode_key, **kwargs)
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoHeatingPowerNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for nominal connected heating load in Watts (Section 9.7)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Heating power"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_heating_power"
        self._attr_native_min_value = 0
        self._attr_native_max_value = 9999
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = UnitOfPower.WATT
        self._attr_mode = "box"
        self._attr_device_class = NumberDeviceClass.POWER

    @property
    def native_value(self) -> float | None:
        h_power = self._manager.config_data.get("heating_power")
        return h_power.get("heating_power") if h_power else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_heating_power(int(value))
                if success:
                    self._manager.config_data["heating_power"] = {"heating_power": int(value)}
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set heating power: %s", err)


class EnstoFloorAreaNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for heated floor area in m² (÷10 m² scale per Section 9.7)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Floor area"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_floor_area"
        self._attr_native_min_value = 0.0
        self._attr_native_max_value = 6553.5
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = "m²"
        self._attr_mode = "box"
        self._attr_device_class = NumberDeviceClass.AREA

    @property
    def native_value(self) -> float | None:
        fa = self._manager.config_data.get("floor_area")
        return fa.get("floor_area") if fa else None

    async def async_set_native_value(self, value: float) -> None:
        rounded = round(float(value), 1)
        try:
            async with self._action_session():
                success = await self._manager.write_floor_area(rounded)
                if success:
                    self._manager.config_data["floor_area"] = {"floor_area": rounded}
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set floor area: %s", err)


class EnstoEnergyUnitPriceNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for energy price per kWh stored on the thermostat (Section 9.7)."""

    def __init__(self, manager, currency: int) -> None:
        super().__init__(manager)
        self._attr_name = "Energy unit price"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_energy_unit_price"
        self._attr_native_min_value = 0
        self._attr_native_max_value = 655.35
        self._attr_native_step = 0.01
        self._attr_mode = "box"
        self._fallback_currency = currency
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def _active_currency(self) -> int:
        eu = self._manager.config_data.get("energy_unit")
        if isinstance(eu, dict) and eu.get("currency_code") in CURRENCY_SYMBOLS:
            return int(eu["currency_code"])
        return self._fallback_currency

    @property
    def native_unit_of_measurement(self) -> str:
        return f"{CURRENCY_SYMBOLS.get(self._active_currency, '€')}/kWh"

    @property
    def native_value(self) -> float | None:
        eu = self._manager.config_data.get("energy_unit")
        return eu.get("price") if eu else None

    async def async_set_native_value(self, value: float) -> None:
        currency = self._active_currency
        try:
            async with self._action_session():
                success = await self._manager.write_energy_unit(currency, value)
                if success:
                    self._manager.config_data["energy_unit"] = {
                        "currency_code": currency,
                        "price": value,
                    }
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set energy unit price: %s", err)


class EnstoLedBrightnessNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for Status LED channel brightness (Red / Green / Blue 0-100%, Section 9.7)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:led-on"
    _attr_mode = "slider"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, manager, channel: str) -> None:
        super().__init__(manager)
        self._channel = channel
        self._attr_name = f"LED brightness {channel}"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_led_brightness_{channel}"
        )

    @property
    def native_value(self) -> float | None:
        led = self._manager.config_data.get("led_brightness")
        if isinstance(led, dict) and self._channel in led:
            return int(led[self._channel])
        return None

    async def async_set_native_value(self, value: float) -> None:
        level = int(round(value))
        try:
            async with self._action_session():
                cur = (
                    self._manager.config_data.get("led_brightness")
                    or await self._manager.read_led_brightness()
                    or {"red": 50, "green": 50, "blue": 50}
                )
                updated = {**cur, self._channel: level}
                ok = await self._manager.write_led_brightness(
                    updated["red"], updated["green"], updated["blue"]
                )
                if ok:
                    self._manager.config_data["led_brightness"] = updated
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set LED brightness (%s): %s", self._channel, err)


class EnstoVacationTempOffsetNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for vacation mode temperature offset."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Vacation temperature offset"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_vacation_temp_offset"
        self._attr_native_min_value = -20.0
        self._attr_native_max_value = 20.0
        self._attr_native_step = 0.5
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._manager.coordinator and self._manager.coordinator.data:
            return self._manager.coordinator.data.get("heating_mode") != "Power"
        return True

    @property
    def native_value(self) -> float | None:
        vac = self._manager.config_data.get("vacation_time")
        return vac.get("offset_temperature") if vac else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("vacation_time")
                    or await self._manager.read_vacation_time()
                )
                if settings:
                    await self._manager.write_vacation_time(
                        time_from=settings["time_from"],
                        time_to=settings["time_to"],
                        offset_temperature=value,
                        offset_percentage=settings.get("offset_percentage", 0),
                        enabled=settings.get("enabled", False),
                    )
                    settings["offset_temperature"] = value
                    self._manager.config_data["vacation_time"] = settings
                    self.async_write_ha_state()
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set vacation temperature offset: %s", err)


class EnstoVacationPowerOffsetNumber(EnstoConfigEntity, NumberEntity):
    """Number entity for vacation mode power offset percentage."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Vacation power offset"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_vacation_power_offset"
        self._attr_native_min_value = -100
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_mode = "box"

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._manager.coordinator and self._manager.coordinator.data:
            return self._manager.coordinator.data.get("heating_mode") == "Power"
        return False

    @property
    def native_value(self) -> float | None:
        vac = self._manager.config_data.get("vacation_time")
        return vac.get("offset_percentage") if vac else None

    async def async_set_native_value(self, value: float) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("vacation_time")
                    or await self._manager.read_vacation_time()
                )
                if settings:
                    await self._manager.write_vacation_time(
                        time_from=settings["time_from"],
                        time_to=settings["time_to"],
                        offset_temperature=settings.get("offset_temperature", 0.0),
                        offset_percentage=int(value),
                        enabled=settings.get("enabled", False),
                    )
                    settings["offset_percentage"] = int(value)
                    self._manager.config_data["vacation_time"] = settings
                    self.async_write_ha_state()
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set vacation power offset: %s", err)


class _EnstoBtExternalControlBaseNumber(EnstoConfigEntity, NumberEntity):
    """Shared availability and helpers for RAM-backed Bluetooth External Control numbers."""

    _required_bt_flag: int = EXT_MODE_ABSOLUTE
    _power_mode_only: bool = False

    def _heating_mode_name(self) -> str:
        if self._manager.coordinator and self._manager.coordinator.data:
            hm = self._manager.coordinator.data.get("heating_mode")
            if hm:
                return str(hm)
        return "Floor" if self._manager.model_profile.has_floor_sensor else "Room"

    @property
    def available(self) -> bool:
        if not super().available or self._manager.is_secondary_in_group():
            return False
        ec = self._manager.config_data.get("external_control")
        if not isinstance(ec, dict) or ec.get("flags_bt") != self._required_bt_flag:
            return False
        is_power = self._heating_mode_name() == "Power"
        return is_power if self._power_mode_only else not is_power


class EnstoExternalControlTemperatureNumber(_EnstoBtExternalControlBaseNumber):
    """RAM-backed Bluetooth External Control absolute target temperature (Section 10.4)."""

    _required_bt_flag = EXT_MODE_ABSOLUTE
    _power_mode_only = False

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "External control temperature"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_external_control_temperature"
        )
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"
        self._attr_icon = "mdi:thermometer"

    @property
    def native_min_value(self) -> float:
        mode_num = MODE_NAME_TO_NUMBER.get(self._heating_mode_name(), HEATING_MODE_ROOM)
        low, _high = self._manager.get_mode_setpoint_limits(mode_num)
        return low

    @property
    def native_max_value(self) -> float:
        mode_num = MODE_NAME_TO_NUMBER.get(self._heating_mode_name(), HEATING_MODE_ROOM)
        _low, high = self._manager.get_mode_setpoint_limits(mode_num)
        return high

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        if not isinstance(ec, dict):
            return None
        if self._heating_mode_name() == "Floor":
            return ec.get("abs_floor_bt")
        return ec.get("abs_room_bt")

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.set_bt_absolute_temperature(float(value))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoExternalControlPowerNumber(_EnstoBtExternalControlBaseNumber):
    """RAM-backed Bluetooth External Control absolute power percentage in Power mode."""

    _required_bt_flag = EXT_MODE_ABSOLUTE
    _power_mode_only = True

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "External control power"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_external_control_power"
        )
        self._attr_native_min_value = 0
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_mode = "box"
        self._attr_icon = "mdi:percent"

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("abs_power_bt") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_bt_external_control(abs_power_bt=int(round(value)))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoExternalControlOffsetNumber(_EnstoBtExternalControlBaseNumber):
    """RAM-backed Bluetooth External Control relative temperature offset (±20.0 °C)."""

    _required_bt_flag = EXT_MODE_RELATIVE
    _power_mode_only = False

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "External control offset"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_external_control_offset"
        )
        self._attr_native_min_value = -20.0
        self._attr_native_max_value = 20.0
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_mode = "box"
        self._attr_icon = "mdi:thermometer-plus"

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("rel_temp_bt") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_bt_external_control(rel_temp_bt=float(value))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoExternalControlPowerOffsetNumber(_EnstoBtExternalControlBaseNumber):
    """RAM-backed Bluetooth External Control relative power offset (±100%) in Power mode."""

    _required_bt_flag = EXT_MODE_RELATIVE
    _power_mode_only = True

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "External control power offset"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_external_control_power_offset"
        )
        self._attr_native_min_value = -100
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_mode = "box"
        self._attr_icon = "mdi:percent-box-outline"

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("rel_power_bt") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_bt_external_control(rel_power_bt=int(round(value)))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class _EnstoIoExternalControlBaseNumber(EnstoConfigEntity, NumberEntity):
    """Base class for Flash-stored wired IO terminal External Control configuration numbers."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_mode = "box"

    @property
    def available(self) -> bool:
        return super().available and not self._manager.is_secondary_in_group()


class EnstoIoExternalControlTemperatureNumber(_EnstoIoExternalControlBaseNumber):
    """Wired IO input absolute floor/room target temperature (Flash, disabled by default)."""

    def __init__(self, manager, target_kind: str) -> None:
        super().__init__(manager)
        self._target_kind = target_kind  # "floor" or "room"
        self._attr_name = f"IO external control {target_kind} temperature"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_io_external_control_{target_kind}_temperature"
        )
        self._attr_native_min_value = 5.0
        self._attr_native_max_value = (
            50.0 if target_kind == "floor" else self._manager.model_profile.room_max_c
        )
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        if not isinstance(ec, dict):
            return None
        return ec.get("abs_floor_io" if self._target_kind == "floor" else "abs_room_io")

    async def async_set_native_value(self, value: float) -> None:
        kw = {"abs_floor_io": float(value)} if self._target_kind == "floor" else {"abs_room_io": float(value)}
        async with self._action_session():
            ok = await self._manager.write_io_external_control(**kw)
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoIoExternalControlPowerNumber(_EnstoIoExternalControlBaseNumber):
    """Wired IO input absolute power target (Flash, disabled by default)."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "IO external control power"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_io_external_control_power"
        )
        self._attr_native_min_value = 0
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("abs_power_io") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_io_external_control(abs_power_io=int(round(value)))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoIoExternalControlOffsetNumber(_EnstoIoExternalControlBaseNumber):
    """Wired IO input relative temperature offset (Flash, disabled by default)."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "IO external control offset"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_io_external_control_offset"
        )
        self._attr_native_min_value = -20.0
        self._attr_native_max_value = 20.0
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = NumberDeviceClass.TEMPERATURE

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("rel_temp_io") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_io_external_control(rel_temp_io=float(value))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoIoExternalControlPowerOffsetNumber(_EnstoIoExternalControlBaseNumber):
    """Wired IO input relative power offset (Flash, disabled by default)."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "IO external control power offset"
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_io_external_control_power_offset"
        )
        self._attr_native_min_value = -100
        self._attr_native_max_value = 100
        self._attr_native_step = 1
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self) -> float | None:
        ec = self._manager.config_data.get("external_control")
        return ec.get("rel_power_io") if isinstance(ec, dict) else None

    async def async_set_native_value(self, value: float) -> None:
        async with self._action_session():
            ok = await self._manager.write_io_external_control(rel_power_io=int(round(value)))
            if ok:
                self.async_write_ha_state()
        if ok and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()
