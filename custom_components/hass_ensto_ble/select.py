"""Support for Ensto BLE selects (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Optional

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry
from .base_entity import EnstoConfigEntity, EnstoCoordinatorEntity
from .const import (
    CURRENCY_MAP,
    CURRENCY_NAME_TO_CODE,
    DEFAULT_KEEPALIVE_SECONDS,
    DOMAIN,
    EXTERNAL_CONTROL_MODE_BY_NAME,
    EXTERNAL_CONTROL_MODES,
    FLOOR_SENSOR_CONFIG,
    FLOOR_SENSOR_TYPE_LABELS,
    MODE_MAP,
    MODE_NAME_TO_NUMBER,
)
from .protocol import get_model_profile

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up selects from a config entry."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()

    selects: list[SelectEntity] = [
        EnstoHeatingModeSelect(coordinator, manager),
        EnstoCurrencySelect(manager),
    ]

    if manager.model_profile.has_floor_sensor:
        selects.append(EnstoFloorSensorSelect(manager))

    if manager.supports_external_control():
        selects.extend(
            [
                EnstoExternalControlModeSelect(manager),
                EnstoIoExternalControlModeSelect(manager),
            ]
        )
    else:
        ent_reg = entity_registry.async_get(hass)
        formatted_mac = dr.format_mac(manager.mac_address)
        for suffix in ("external_control_mode", "io_external_control_mode"):
            eid = ent_reg.async_get_entity_id("select", DOMAIN, f"{formatted_mac}_{suffix}")
            if eid:
                ent_reg.async_remove(eid)

    async_add_entities(selects, False)


class EnstoHeatingModeSelect(EnstoCoordinatorEntity, SelectEntity):
    """Representation of Ensto Heating Mode select backed by coordinator."""

    def __init__(self, coordinator, manager) -> None:
        """Initialize heating mode select."""
        super().__init__(coordinator, manager)
        self._attr_name = "Heating mode"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_heating_mode_select"

    @property
    def current_option(self) -> Optional[str]:
        """Return current heating mode directly from coordinator real-time data."""
        if self.coordinator.data:
            return self.coordinator.data.get("heating_mode")
        return None

    @property
    def options(self) -> list[str]:
        """Return supported heating modes for this model/firmware (Section 2.2 & 9.4)."""
        get_modes = getattr(self._manager, "get_supported_heating_modes", None)
        if callable(get_modes):
            modes = get_modes()
            if isinstance(modes, list) and modes:
                return [MODE_MAP[num] for num in sorted(modes) if num in MODE_MAP]

        profile = get_model_profile(getattr(self._manager, "model_number", None))
        return [MODE_MAP[num] for num in sorted(profile.supported_modes) if num in MODE_MAP]

    async def async_select_option(self, option: str) -> None:
        """Change heating mode on the device."""
        mode_number = MODE_NAME_TO_NUMBER[option]
        async with self._action_session():
            success = await self._manager.write_heating_mode(mode_number)
            if success:
                if self.coordinator.data is not None:
                    self.coordinator.data["heating_mode"] = option
                    self.coordinator.data["heating_mode_number"] = mode_number
                self._manager.config_data["heating_mode"] = {
                    "mode_number": mode_number,
                    "mode_name": option,
                }
                self.async_write_ha_state()
        if success:
            await self.coordinator.async_request_refresh()


class EnstoFloorSensorSelect(EnstoConfigEntity, SelectEntity):
    """Representation of Ensto NTC Floor Sensor Type select (Section 9.4)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        """Initialize floor sensor select."""
        super().__init__(manager)
        self._attr_name = "Floor sensor type"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_floor_sensor_select"

    @property
    def current_option(self) -> Optional[str]:
        """Return current floor sensor type label from config cache."""
        fs = self._manager.config_data.get("floor_sensor_type")
        if fs:
            sensor_type = fs.get("sensor_type")
            if sensor_type in FLOOR_SENSOR_TYPE_LABELS:
                return FLOOR_SENSOR_TYPE_LABELS[sensor_type]
        return None

    @property
    def options(self) -> list[str]:
        """Return selectable NTC presets, preserving 6.8 kΩ / 20 kΩ if active on device."""
        opts = list(FLOOR_SENSOR_CONFIG.keys())
        cur = self.current_option
        if cur and cur not in opts:
            opts.insert(0, cur)
        return opts

    async def async_select_option(self, option: str) -> None:
        """Write selected NTC floor sensor curve preset."""
        if option not in FLOOR_SENSOR_CONFIG:
            _LOGGER.warning(
                "Preset parameters for %s are managed by the thermostat; keeping current curve",
                option,
            )
            return
        try:
            async with self._action_session():
                success = await self._manager.write_floor_sensor_config(FLOOR_SENSOR_CONFIG[option])
                if success:
                    self._manager.config_data["floor_sensor_type"] = {
                        **FLOOR_SENSOR_CONFIG[option],
                        "sensor_type_label": option,
                    }
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Error setting floor sensor type: %s", err)


class EnstoCurrencySelect(EnstoConfigEntity, SelectEntity):
    """Select entity for Energy Unit currency stored on the thermostat (Section 9.7)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:currency-eur"
    _attr_name = "Energy currency"

    def __init__(self, manager) -> None:
        """Initialize energy currency select."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_energy_currency"
        self._attr_options = list(CURRENCY_MAP.values())

    @property
    def current_option(self) -> Optional[str]:
        """Return currency code string stored on the thermostat."""
        eu = self._manager.config_data.get("energy_unit")
        if isinstance(eu, dict):
            code = eu.get("currency_code")
            if code in CURRENCY_MAP:
                return CURRENCY_MAP[code]
        return None

    async def async_select_option(self, option: str) -> None:
        """Write updated currency code while keeping stored kWh price."""
        code = CURRENCY_NAME_TO_CODE.get(option)
        if code is None:
            return
        async with self._action_session():
            eu = self._manager.config_data.get("energy_unit") or await self._manager.read_energy_unit()
            price = float(eu.get("price", 0.0)) if eu else 0.0
            success = await self._manager.write_energy_unit(code, price)
            if success:
                self._manager.config_data["energy_unit"] = {
                    "currency_code": code,
                    "currency_name": option,
                    "price": price,
                }
                self.async_write_ha_state()
                async_dispatcher_send(
                    self.hass, f"ensto_config_updated_{self._manager.mac_address}"
                )
        if success and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoExternalControlModeSelect(EnstoConfigEntity, SelectEntity):
    """Select entity for Bluetooth External Control mode (Off / Absolute / Relative, Section 10)."""

    _attr_icon = "mdi:bluetooth-connect"
    _attr_name = "External control mode"

    def __init__(self, manager) -> None:
        """Initialize Bluetooth external control mode select."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_external_control_mode"
        self._attr_options = list(EXTERNAL_CONTROL_MODES.values())

    @property
    def available(self) -> bool:
        """Unavailable if thermostat is a Secondary in a primary-secondary group."""
        return super().available and not self._manager.is_secondary_in_group()

    @property
    def current_option(self) -> Optional[str]:
        """Return current Bluetooth External Control mode."""
        ec = self._manager.config_data.get("external_control")
        if isinstance(ec, dict):
            return ec.get("bt_mode_name", "Off")
        return "Off"

    async def async_select_option(self, option: str) -> None:
        """Switch Bluetooth External Control mode (Off / Absolute / Relative)."""
        flags_bt = EXTERNAL_CONTROL_MODE_BY_NAME.get(option)
        if flags_bt is None:
            return
        try:
            async with self._action_session():
                ok = await self._manager.write_bt_external_control(flags_bt=flags_bt)
                if ok:
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set Bluetooth external control mode: %s", err)


class EnstoIoExternalControlModeSelect(EnstoConfigEntity, SelectEntity):
    """Select entity for wired IO input External Control mode (disabled by default, Section 10.3)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:electric-switch"
    _attr_name = "IO external control mode"

    def __init__(self, manager) -> None:
        """Initialize wired IO external control mode select."""
        super().__init__(manager)
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_io_external_control_mode"
        )
        self._attr_options = list(EXTERNAL_CONTROL_MODES.values())

    @property
    def available(self) -> bool:
        """Unavailable if thermostat is a Secondary in a primary-secondary group."""
        return super().available and not self._manager.is_secondary_in_group()

    @property
    def current_option(self) -> Optional[str]:
        """Return current wired IO External Control mode."""
        ec = self._manager.config_data.get("external_control")
        if isinstance(ec, dict):
            return ec.get("io_mode_name", "Off")
        return "Off"

    async def async_select_option(self, option: str) -> None:
        """Switch wired IO External Control mode (Off / Absolute / Relative)."""
        flags_io = EXTERNAL_CONTROL_MODE_BY_NAME.get(option)
        if flags_io is None:
            return
        try:
            async with self._action_session():
                ok = await self._manager.write_io_external_control(flags_io=flags_io)
                if ok:
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set IO external control mode: %s", err)
