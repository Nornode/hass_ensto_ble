"""Native Climate platform for Ensto BLE thermostats (v1.0.0).

Uses the RAM-backed Bluetooth External Control channel (Section 10) for zero-flash-wear
setpoint adjustments, auto-engaging Absolute mode on `set_temperature` and providing a
`dial` preset to release control back to the physical dial.
"""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.climate import (
    PRESET_BOOST,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry
from .base_entity import EnstoCoordinatorEntity
from .const import (
    CONNECTION_MODE_ON_DEMAND,
    DEFAULT_KEEPALIVE_SECONDS,
    EXT_FLAG_WRITE_MASK,
    EXT_MODE_ABSOLUTE,
    EXT_MODE_OFF,
    EXT_MODE_RELATIVE,
    HEATING_MODE_FLOOR,
    HEATING_MODE_POWER,
    HEATING_MODE_ROOM,
    MODE_NAME_TO_NUMBER,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)

PRESET_DIAL = "dial"
PRESET_EXTERNAL = "external"
PRESET_OFFSET = "offset"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the native Ensto BLE climate entity."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()
    async_add_entities([EnstoClimateEntity(coordinator, manager)], False)


class EnstoClimateEntity(EnstoCoordinatorEntity, ClimateEntity):
    """Representation of an Ensto BLE Thermostat."""

    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_hvac_mode = HVACMode.HEAT
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, coordinator, manager) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_climate"

    async def async_added_to_hass(self) -> None:
        """Subscribe to config cache updates as well as coordinator updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"ensto_config_updated_{self._manager.mac_address}",
                self.async_write_ha_state,
            )
        )

    def _active_heating_mode_name(self) -> str:
        if self.coordinator.data and self.coordinator.data.get("heating_mode"):
            return str(self.coordinator.data["heating_mode"])
        hm = self._manager.config_data.get("heating_mode")
        if isinstance(hm, dict) and hm.get("mode_name"):
            return str(hm["mode_name"])
        return "Floor" if self._manager.model_profile.has_floor_sensor else "Room"

    def _active_heating_mode_number(self) -> int:
        name = self._active_heating_mode_name()
        return MODE_NAME_TO_NUMBER.get(
            name,
            HEATING_MODE_FLOOR
            if self._manager.model_profile.has_floor_sensor
            else HEATING_MODE_ROOM,
        )

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return supported climate features based on firmware, group role, and mode."""
        if self._manager.is_secondary_in_group():
            return ClimateEntityFeature(0)

        features = ClimateEntityFeature.PRESET_MODE
        if (
            self._manager.supports_external_control()
            and self._active_heating_mode_number() != HEATING_MODE_POWER
        ):
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def preset_modes(self) -> list[str]:
        """Return supported preset modes."""
        if self._manager.is_secondary_in_group():
            return []
        if self._manager.supports_external_control():
            return [PRESET_DIAL, PRESET_EXTERNAL, PRESET_OFFSET, PRESET_BOOST]
        return [PRESET_DIAL, PRESET_BOOST]

    @property
    def preset_mode(self) -> str | None:
        """Return active preset mode reflecting Bluetooth External Control or Boost."""
        if self._manager.is_secondary_in_group():
            return None

        bt_flags: int | None = None
        if self.coordinator.data:
            raw_flags = self.coordinator.data.get("external_control_flags_bt")
            if isinstance(raw_flags, int):
                bt_flags = raw_flags & EXT_FLAG_WRITE_MASK

        if bt_flags is None:
            ec = self._manager.config_data.get("external_control")
            if isinstance(ec, dict) and isinstance(ec.get("flags_bt"), int):
                bt_flags = ec["flags_bt"] & EXT_FLAG_WRITE_MASK

        if bt_flags == EXT_MODE_ABSOLUTE:
            return PRESET_EXTERNAL
        if bt_flags == EXT_MODE_RELATIVE:
            return PRESET_OFFSET
        if self.coordinator.data and self.coordinator.data.get("boost_enabled"):
            return PRESET_BOOST
        return PRESET_DIAL

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return current HVAC heating/idle action from relay state."""
        if not self.coordinator.data:
            return None
        return (
            HVACAction.HEATING
            if self.coordinator.data.get("relay_active")
            else HVACAction.IDLE
        )

    @property
    def current_temperature(self) -> float | None:
        """Return measured temperature matching the active regulation mode."""
        if not self.coordinator.data:
            return None
        mode = self._active_heating_mode_name()
        floor_t = self.coordinator.data.get("floor_temperature")
        room_t = self.coordinator.data.get("room_temperature")
        if mode == "Floor":
            return floor_t if floor_t is not None else room_t
        if mode in ("Room", "Combination"):
            return room_t if room_t is not None else floor_t
        return floor_t if floor_t is not None else room_t

    @property
    def target_temperature(self) -> float | None:
        """Return active resolved target temperature (None in Power duty-cycle mode)."""
        if not self.coordinator.data:
            return None
        if self._active_heating_mode_number() == HEATING_MODE_POWER:
            return None
        return self.coordinator.data.get("target_temperature")

    @property
    def min_temp(self) -> float:
        """Return dynamic minimum setpoint for the active heating mode."""
        mode_num = self._active_heating_mode_number()
        if mode_num == HEATING_MODE_POWER:
            return 5.0
        low, _high = self._manager.get_mode_setpoint_limits(mode_num)
        return low

    @property
    def max_temp(self) -> float:
        """Return dynamic maximum setpoint for the active heating mode."""
        mode_num = self._active_heating_mode_number()
        if mode_num == HEATING_MODE_POWER:
            return 35.0
        _low, high = self._manager.get_mode_setpoint_limits(mode_num)
        return high

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return JSON-serializable supplementary thermostat state attributes."""
        data = self.coordinator.data or {}
        return {
            "heating_mode": data.get("heating_mode"),
            "active_mode": data.get("active_mode"),
            "floor_temperature": data.get("floor_temperature"),
            "room_temperature": data.get("room_temperature"),
            "external_control_status": data.get("external_control_status"),
            "dial_position_pct": data.get("dial_power"),
            "output_power_pct": data.get("output_power"),
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Ensto BLE thermostats do not have a BLE power-off register; HEAT is always active."""
        if hvac_mode != HVACMode.HEAT:
            raise HomeAssistantError("Ensto BLE thermostats only support HVAC mode 'heat'")

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature, automatically engaging RAM-backed Bluetooth Absolute mode."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        if not self._manager.supports_external_control():
            raise HomeAssistantError(
                "Direct target temperature control requires thermostat firmware 1.7 or newer"
            )
        if self._manager.is_secondary_in_group():
            raise HomeAssistantError(
                "Cannot set target temperature directly on a secondary thermostat in a group"
            )
        if self._active_heating_mode_number() == HEATING_MODE_POWER:
            raise HomeAssistantError(
                "Cannot set target temperature while thermostat is in Power duty-cycle mode"
            )

        target = round(float(temperature), 1)
        await self._manager.ensure_connection(force=True)
        async with self._coordinator_lock():
            try:
                ok = await self._manager.set_bt_absolute_temperature(target)
                if not ok:
                    raise HomeAssistantError("Failed to write Bluetooth External Control target")
                if self.coordinator.data is not None:
                    self.coordinator.data["target_temperature"] = target
                    self.coordinator.data["external_control_flags_bt"] = EXT_MODE_ABSOLUTE
                self.async_write_ha_state()
            finally:
                if self._manager.connection_mode == CONNECTION_MODE_ON_DEMAND:
                    await self._manager.disconnect_session()

        await self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Switch between physical dial, Bluetooth external control, offset, or boost."""
        if preset_mode not in self.preset_modes:
            raise HomeAssistantError(f"Unsupported preset mode: {preset_mode}")

        await self._manager.ensure_connection(force=True)
        async with self._coordinator_lock():
            try:
                if preset_mode == PRESET_DIAL:
                    if self._manager.supports_external_control():
                        await self._manager.release_bt_external_control()
                    if self.coordinator.data and self.coordinator.data.get("boost_enabled"):
                        boost_cfg = (
                            self._manager.config_data.get("boost")
                            or await self._manager.read_boost()
                            or {}
                        )
                        await self._manager.write_boost(
                            enabled=False,
                            offset_degrees=boost_cfg.get("offset_degrees", 2.0),
                            offset_percentage=boost_cfg.get("offset_percentage", 0),
                            duration_minutes=boost_cfg.get("setpoint_minutes", 60),
                        )
                    if self.coordinator.data is not None:
                        self.coordinator.data["external_control_flags_bt"] = EXT_MODE_OFF
                        self.coordinator.data["boost_enabled"] = False

                elif preset_mode == PRESET_EXTERNAL:
                    current_target = self.target_temperature
                    if current_target is None:
                        current_target = 21.0
                    clamped = max(self.min_temp, min(self.max_temp, float(current_target)))
                    await self._manager.set_bt_absolute_temperature(clamped)
                    if self.coordinator.data is not None:
                        self.coordinator.data["external_control_flags_bt"] = EXT_MODE_ABSOLUTE

                elif preset_mode == PRESET_OFFSET:
                    await self._manager.write_bt_external_control(flags_bt=EXT_MODE_RELATIVE)
                    if self.coordinator.data is not None:
                        self.coordinator.data["external_control_flags_bt"] = EXT_MODE_RELATIVE

                elif preset_mode == PRESET_BOOST:
                    if self._manager.supports_external_control():
                        ec = self._manager.config_data.get("external_control")
                        if isinstance(ec, dict) and ec.get("flags_bt", EXT_MODE_OFF) != EXT_MODE_OFF:
                            await self._manager.release_bt_external_control()
                    boost_cfg = (
                        self._manager.config_data.get("boost")
                        or await self._manager.read_boost()
                        or {}
                    )
                    await self._manager.write_boost(
                        enabled=True,
                        offset_degrees=boost_cfg.get("offset_degrees", 2.0),
                        offset_percentage=boost_cfg.get("offset_percentage", 0),
                        duration_minutes=boost_cfg.get("setpoint_minutes", 60) or 60,
                    )
                    if self.coordinator.data is not None:
                        self.coordinator.data["boost_enabled"] = True

                self.async_write_ha_state()
            finally:
                if self._manager.connection_mode == CONNECTION_MODE_ON_DEMAND:
                    await self._manager.disconnect_session()

        await self.coordinator.async_request_refresh()
