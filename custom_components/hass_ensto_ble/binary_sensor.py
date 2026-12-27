"""Support for Ensto BLE binary sensors (v1.0.0)."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry
from .base_entity import EnstoCoordinatorEntity
from .const import CONNECTION_MODE_ON_DEMAND

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensors from a config entry."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()

    async_add_entities(
        [
            EnstoConnectivityBinarySensor(coordinator, manager),
            EnstoHeatingBinarySensor(coordinator, manager),
            EnstoBoostBinarySensor(coordinator, manager),
            EnstoProblemBinarySensor(coordinator, manager),
        ]
    )


class EnstoConnectivityBinarySensor(EnstoCoordinatorEntity, BinarySensorEntity):
    """Diagnostic binary sensor indicating whether the thermostat BLE link is healthy."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Connectivity"

    def __init__(self, coordinator, manager) -> None:
        """Initialize the connectivity binary sensor."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_connectivity"

    @property
    def available(self) -> bool:
        """Connectivity sensor stays available to report disconnected status."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True if coordinator update succeeded and device is reachable."""
        if getattr(self._manager, "connection_mode", None) == CONNECTION_MODE_ON_DEMAND:
            return bool(self.coordinator.last_update_success and self._manager.available)
        return (
            self.coordinator.last_update_success
            and self._manager.client is not None
            and getattr(self._manager.client, "is_connected", False)
            and getattr(self._manager, "_authenticated", False)
        )


class EnstoHeatingBinarySensor(EnstoCoordinatorEntity, BinarySensorEntity):
    """Binary sensor indicating whether the thermostat heating output (relay/TRIAC) is on."""

    _attr_device_class = BinarySensorDeviceClass.HEAT
    _attr_name = "Heating"

    def __init__(self, coordinator, manager) -> None:
        """Initialize the heating binary sensor."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_heating"

    @property
    def is_on(self) -> bool | None:
        """Return True when heating output is active."""
        if not self.coordinator.data:
            return None
        return bool(self.coordinator.data.get("relay_active", False))


class EnstoBoostBinarySensor(EnstoCoordinatorEntity, BinarySensorEntity):
    """Binary sensor indicating whether temporary Boost mode is active."""

    _attr_icon = "mdi:rocket-launch-outline"
    _attr_name = "Boost active"

    def __init__(self, coordinator, manager) -> None:
        """Initialize the boost binary sensor."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_boost_active"

    @property
    def is_on(self) -> bool | None:
        """Return True when Boost is currently active."""
        if not self.coordinator.data:
            return None
        return bool(self.coordinator.data.get("boost_enabled", False))


class EnstoProblemBinarySensor(EnstoCoordinatorEntity, BinarySensorEntity):
    """Diagnostic binary sensor indicating whether any thermostat alarm bit is active."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Problem"

    def __init__(self, coordinator, manager) -> None:
        """Initialize the problem binary sensor."""
        super().__init__(coordinator, manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_problem"

    @property
    def is_on(self) -> bool | None:
        """Return True when alarm_code is non-zero."""
        if not self.coordinator.data:
            return None
        return bool(self.coordinator.data.get("alarm_code", 0) != 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return JSON-serializable active alarm details."""
        if not self.coordinator.data:
            return {"alarm_code": 0, "active_alarms": []}
        return {
            "alarm_code": int(self.coordinator.data.get("alarm_code", 0)),
            "active_alarms": list(self.coordinator.data.get("active_alarms", [])),
        }
