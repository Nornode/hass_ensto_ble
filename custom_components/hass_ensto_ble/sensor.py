"""Support for Ensto BLE sensors (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import EnstoConfigEntry
from .base_entity import EnstoBaseEntity, EnstoConfigEntity, EnstoCoordinatorEntity
from .const import DEFAULT_KEEPALIVE_SECONDS, DOMAIN
from .protocol import parse_firmware_tuple

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)

UNIT_MINUTES = "min"


class EnstoBaseSensor(EnstoCoordinatorEntity, SensorEntity):
    """Base class for Ensto sensors backed by DataUpdateCoordinator."""

    def __init__(self, coordinator, manager, sensor_type: str) -> None:
        """Initialize the base sensor."""
        super().__init__(coordinator, manager)
        self._sensor_type = sensor_type
        self._attr_should_poll = False
        self._data_key: str | None = None

    @property
    def native_value(self):
        """Return native value directly from coordinator data."""
        if not self.coordinator.data or self._data_key is None:
            return None
        return self.coordinator.data.get(self._data_key)


def _clean_registry_entity(hass: HomeAssistant, unique_id: str) -> None:
    """Remove an obsolete sensor entity from the registry if present."""
    try:
        ent_reg = entity_registry.async_get(hass)
        entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, unique_id)
        if entity_id:
            _LOGGER.info("Removing obsolete sensor entity %s", entity_id)
            ent_reg.async_remove(entity_id)
    except Exception as err:
        _LOGGER.debug("Could not inspect entity registry for %s: %s", unique_id, err)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors from a config entry."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()
    parsed_data = coordinator.data
    sensors: list[SensorEntity] = []
    formatted_mac = dr.format_mac(manager.mac_address)

    # Ensure legacy v0.6.x string state sensors are cleaned up if not already removed
    _clean_registry_entity(hass, f"{formatted_mac}_relay_state")
    _clean_registry_entity(hass, f"{formatted_mac}_boost_state")

    if parsed_data is not None:
        sensors.extend(
            [
                EnstoTemperatureSensor(coordinator, manager, "target"),
                EnstoPercentageSensor(coordinator, manager, "target_power", "Target power"),
                EnstoModeSensor(coordinator, manager, "active"),
                EnstoModeSensor(coordinator, manager, "heating"),
                EnstoNumberSensor(coordinator, manager, "boost_setpoint"),
                EnstoNumberSensor(coordinator, manager, "boost_remaining"),
                EnstoNumberSensor(coordinator, manager, "alarm"),
                EnstoDateTimeSensor(manager),
                EnstoPowerConsumptionSensor(coordinator, manager),
                EnstoNameSensor(manager),
                EnstoCurrentPowerSensor(coordinator, manager),
                EnstoEnergySensor(manager),
            ]
        )

        # Dial position percentage (Real-Time Indication byte 19, FW >= 1.6)
        if (
            parsed_data.get("dial_power") is not None
            or parse_firmware_tuple(getattr(manager, "sw_version", None)) >= (1, 6, 0)
        ):
            sensors.append(
                EnstoPercentageSensor(coordinator, manager, "dial_power", "Dial position")
            )

        # Output power percentage & External Control active summary (FW >= 1.7)
        if manager.supports_external_control() and (
            parsed_data.get("output_power") is not None or manager.supports_external_control()
        ):
            sensors.append(
                EnstoPercentageSensor(coordinator, manager, "output_power", "Output power")
            )
            sensors.append(EnstoExternalControlStatusSensor(coordinator, manager))
        else:
            _clean_registry_entity(hass, f"{formatted_mac}_output_power")
            _clean_registry_entity(hass, f"{formatted_mac}_external_control_status")

        # Manufacturing date diagnostic sensor
        if getattr(manager, "manufacturing_date", None):
            sensors.append(EnstoManufacturingDateSensor(manager))

        # Primary-Secondary group diagnostic sensors (ELTE6-BT / EPHE5-BT FW >= 1.10.2)
        if manager.supports_primary_secondary():
            sensors.extend(
                [
                    EnstoGroupRoleSensor(manager),
                    EnstoSecondaryCountSensor(manager),
                ]
            )
        else:
            _clean_registry_entity(hass, f"{formatted_mac}_group_role")
            _clean_registry_entity(hass, f"{formatted_mac}_secondary_count")

        # Floor sensor: models without a floor sensor report 0 in Real-Time Indication (Section 9.6)
        if parsed_data.get("floor_temperature") is not None and parsed_data.get("floor_temperature", 0) != 0:
            sensors.append(EnstoTemperatureSensor(coordinator, manager, "floor"))

        # Room sensor: omit on floor-only models or when disconnected/absent, and clean stale registry entry
        if parsed_data.get("room_temperature") is not None and manager.model_profile.has_room_sensor:
            sensors.append(EnstoTemperatureSensor(coordinator, manager, "room"))
        else:
            _clean_registry_entity(hass, f"{formatted_mac}_room_temp")

    async_add_entities(sensors, False)


class EnstoTemperatureSensor(EnstoBaseSensor):
    """Temperature sensor for Ensto thermostat."""

    def __init__(self, coordinator, manager, sensor_type: str) -> None:
        """Initialize the temperature sensor."""
        super().__init__(coordinator, manager, sensor_type)
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT

        if sensor_type == "room":
            self._attr_name = "Room temperature"
            self._data_key = "room_temperature"
        elif sensor_type == "floor":
            self._attr_name = "Floor temperature"
            self._data_key = "floor_temperature"
        else:
            self._attr_name = "Target temperature"
            self._data_key = "target_temperature"

        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_{sensor_type}_temp"


class EnstoPercentageSensor(EnstoBaseSensor):
    """Percentage sensor for Target power, Dial position, and Output power."""

    def __init__(self, coordinator, manager, data_key: str, name: str) -> None:
        """Initialize the percentage sensor."""
        super().__init__(coordinator, manager, data_key)
        self._attr_name = name
        self._data_key = data_key
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_{data_key}"


class EnstoModeSensor(EnstoBaseSensor):
    """Mode sensor for Ensto thermostat."""

    def __init__(self, coordinator, manager, sensor_type: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, manager, sensor_type)
        if sensor_type == "active":
            self._attr_name = "Active mode"
            self._data_key = "active_mode"
        else:
            self._attr_name = "Heating mode"
            self._data_key = "heating_mode"

        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_{sensor_type}_mode"


class EnstoNumberSensor(EnstoBaseSensor):
    """Boost countdown and alarm summary sensors."""

    def __init__(self, coordinator, manager, sensor_type: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, manager, sensor_type)

        if "boost" in sensor_type:
            self._attr_native_unit_of_measurement = UNIT_MINUTES
            if sensor_type == "boost_setpoint":
                self._attr_name = "Boost setpoint"
                self._data_key = "boost_setpoint_minutes"
            else:
                self._attr_name = "Boost remaining"
                self._data_key = "boost_remaining_minutes"
        else:
            self._attr_name = "Alarm status"
            self._data_key = "alarm_code"
            self._active_alarms_key = "active_alarms"

        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_{sensor_type}"

    @property
    def native_value(self):
        """Return formatted alarm string or boost minute count."""
        if not self.coordinator.data:
            return None
        if hasattr(self, "_active_alarms_key"):
            active_alarms = self.coordinator.data.get(self._active_alarms_key, [])
            alarm_code = self.coordinator.data.get(self._data_key, 0)
            if not active_alarms:
                return "No active errors"
            return f"Error {alarm_code}: {', '.join(active_alarms)}"

        return self.coordinator.data.get(self._data_key)


class EnstoExternalControlStatusSensor(EnstoCoordinatorEntity, SensorEntity):
    """Sensor reporting which External Control source (Bluetooth / IO) is currently active."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:remote"
    _attr_name = "External control status"

    def __init__(self, coordinator, manager) -> None:
        """Initialize the external control status sensor."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = (
            f"{dr.format_mac(self._manager.mac_address)}_external_control_status"
        )

    @property
    def native_value(self) -> str | None:
        """Return active external control summary from RTI, config cache, or advertisements."""
        if self.coordinator.data and self.coordinator.data.get("external_control_status"):
            return str(self.coordinator.data["external_control_status"])
        ec = self._manager.config_data.get("external_control")
        if isinstance(ec, dict) and ec.get("status_summary"):
            return str(ec["status_summary"])
        adv = getattr(self._manager, "last_advertisement", None)
        if adv is not None and adv.external_control_status_name:
            return adv.external_control_status_name
        return "None"


class EnstoManufacturingDateSensor(EnstoBaseEntity, SensorEntity):
    """Diagnostic sensor exposing the thermostat's factory Manufacturing Date (0x2A85)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:factory"
    _attr_name = "Manufacturing date"
    _attr_should_poll = False

    def __init__(self, manager) -> None:
        """Initialize the manufacturing date sensor."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_manufacturing_date"

    @property
    def native_value(self) -> str | None:
        """Return ISO YYYY-MM-DD manufacturing date."""
        return getattr(self._manager, "manufacturing_date", None)


class EnstoGroupRoleSensor(EnstoConfigEntity, SensorEntity):
    """Diagnostic sensor exposing Primary-Secondary group role (Normal/Primary/Secondary/Orphan)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:account-group-outline"
    _attr_name = "Group role"

    def __init__(self, manager) -> None:
        """Initialize the group role sensor."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_group_role"

    @property
    def native_value(self) -> str | None:
        """Return group role from Primary Control Data or BLE advertisement."""
        pc = self._manager.config_data.get("primary_control")
        if isinstance(pc, dict) and pc.get("state_name"):
            return str(pc["state_name"])
        adv = getattr(self._manager, "last_advertisement", None)
        if adv is not None:
            return adv.operating_mode_name
        return None


class EnstoSecondaryCountSensor(EnstoConfigEntity, SensorEntity):
    """Diagnostic sensor exposing number of paired secondary heaters in a group."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:counter"
    _attr_name = "Secondary count"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, manager) -> None:
        """Initialize the secondary count sensor."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_secondary_count"

    @property
    def native_value(self) -> int | None:
        """Return number of configured secondary thermostats."""
        pc = self._manager.config_data.get("primary_control")
        if isinstance(pc, dict) and pc.get("secondary_count") is not None:
            return int(pc["secondary_count"])
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return maximum supported secondaries if reported by firmware."""
        pc = self._manager.config_data.get("primary_control")
        if isinstance(pc, dict) and pc.get("max_secondaries") is not None:
            return {"max_secondaries": int(pc["max_secondaries"])}
        return {}


class EnstoDateTimeSensor(EnstoConfigEntity, SensorEntity):
    """DateTime display sensor for Ensto thermostat."""

    def __init__(self, manager) -> None:
        """Initialize the sensor."""
        super().__init__(manager)
        self._attr_name = "Date and time"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_datetime"
        self._attr_native_value = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to datetime updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"ensto_datetime_update_{self._manager.mac_address}",
                self._handle_datetime_update,
            )
        )
        self._update_display_time()

    @callback
    def _handle_datetime_update(self) -> None:
        """Update display when clock sync dispatches."""
        self._update_display_time()
        self.async_write_ha_state()

    def _update_display_time(self) -> None:
        """Format local time string for state."""
        self._attr_native_value = dt_util.as_local(dt_util.utcnow()).strftime("%-d.%-m.%Y %-H:%M")


class EnstoPowerConsumptionSensor(EnstoCoordinatorEntity, SensorEntity):
    """Sensor for monitoring heating duty ratio and historical buffers."""

    # Exclude large 168-hour history arrays from Home Assistant Recorder database writes
    # to avoid exceeding the 16 KB state_attributes recorder threshold.
    _unrecorded_attributes = frozenset(
        {"last_24h", "last_7_days", "last_12_months", "temperature_history"}
    )

    def __init__(self, coordinator, manager) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, manager)
        self._attr_name = "Power usage"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_power_usage"
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return latest hourly heating duty ratio from coordinator data."""
        if not self.coordinator.data:
            return None
        pc = self.coordinator.data.get("power_consumption")
        if pc and pc.get("measurements"):
            return pc["measurements"][0]["ratio"]
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return JSON-serializable power and temperature history attributes."""
        attrs: dict[str, list[dict[str, Any]]] = {
            "last_24h": [],
            "last_7_days": [],
            "last_12_months": [],
            "temperature_history": [],
        }
        if not self.coordinator.data:
            return attrs

        pc = self.coordinator.data.get("power_consumption")
        if pc and pc.get("measurements"):
            attrs["last_24h"] = [
                {
                    "time": m["timestamp"].isoformat(),
                    "ratio": m["ratio"],
                }
                for m in pc["measurements"]
            ]

        md = self.coordinator.data.get("monitoring_data")
        if md:
            attrs["last_7_days"] = md.get("daily_power", [])
            attrs["last_12_months"] = md.get("monthly_power", [])
            attrs["temperature_history"] = md.get("temperature_history", [])

        return attrs


class EnstoNameSensor(EnstoBaseEntity, SensorEntity):
    """Diagnostic Name sensor for Ensto thermostat."""

    def __init__(self, manager) -> None:
        """Initialize the sensor."""
        super().__init__(manager)
        self._attr_name = "Name"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_name"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_should_poll = False

    @property
    def native_value(self):
        """Return the device name."""
        return self._manager.device_name


class EnstoCurrentPowerSensor(EnstoCoordinatorEntity, SensorEntity):
    """Current power consumption sensor showing real-time heating power usage in Watts."""

    def __init__(self, coordinator, manager) -> None:
        """Initialize the current power sensor."""
        super().__init__(coordinator, manager)
        self._attr_name = "Current power"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_current_power"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfPower.WATT
        self._attr_should_poll = False

    @property
    def heating_power(self) -> int:
        """Return configured nominal heating power from config cache."""
        hp = self._manager.config_data.get("heating_power")
        if hp:
            return int(hp.get("heating_power", 0))
        return 0

    @property
    def available(self) -> bool:
        """Available when nominal heating power (>0 W) is configured and device is available."""
        return super().available and self.heating_power > 0

    @property
    def native_value(self) -> float | int | None:
        """Calculate instantaneous power from nominal heating power, relay state, and output level."""
        if not self.coordinator.data or self.heating_power <= 0:
            return None
        relay_active = bool(self.coordinator.data.get("relay_active", False))
        if not relay_active:
            return 0
        output_pct = self.coordinator.data.get("output_power")
        if isinstance(output_pct, (int, float)) and 0 < output_pct < 100:
            return round(self.heating_power * (output_pct / 100.0), 1)
        return self.heating_power


class EnstoEnergySensor(EnstoBaseEntity, SensorEntity, RestoreEntity):
    """Cumulative energy consumption sensor (kWh) integrated from Current Power."""

    def __init__(self, manager) -> None:
        """Initialize the energy sensor."""
        super().__init__(manager)
        self._attr_name = "Energy consumption"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_energy_consumption"
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        if self._attr_native_value is None:
            self._attr_native_value = 0.0

        self._power_entity_id: str | None = None
        self._last_time = None

    async def async_added_to_hass(self) -> None:
        """Restore previous kWh total and link Current Power entity."""
        await super().async_added_to_hass()

        old_state = await self.async_get_last_state()
        if old_state and old_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            try:
                self._attr_native_value = float(old_state.state)
            except ValueError:
                _LOGGER.warning(
                    "Could not restore energy value for %s: invalid state %s",
                    self._attr_name,
                    old_state.state,
                )

        registry = entity_registry.async_get(self.hass)
        target_unique_id = f"{dr.format_mac(self._manager.mac_address)}_current_power"
        self._power_entity_id = registry.async_get_entity_id("sensor", DOMAIN, target_unique_id)
        if not self._power_entity_id:
            for entry in registry.entities.values():
                if entry.unique_id == target_unique_id:
                    self._power_entity_id = entry.entity_id
                    break

    async def async_update(self) -> None:
        """Integrate instantaneous power over elapsed time."""
        try:
            now = dt_util.utcnow()
            if not self._power_entity_id:
                return

            state = self.hass.states.get(self._power_entity_id)
            if state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    current_power = float(state.state)
                except ValueError:
                    current_power = 0.0

                if self._last_time is not None:
                    time_diff = (now - self._last_time).total_seconds() / 3600.0
                    energy_used = (current_power * time_diff) / 1000.0
                    self._attr_native_value += energy_used

            self._last_time = now
        except Exception as err:
            _LOGGER.error("Error updating energy sensor for [%s]: %s", self._manager.mac_address, err)
