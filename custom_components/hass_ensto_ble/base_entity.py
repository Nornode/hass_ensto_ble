"""Base entity classes for Ensto BLE integration (v1.0.0)."""
from __future__ import annotations

import contextlib

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONNECTION_MODE_ON_DEMAND, DOMAIN


def _build_device_info(manager) -> DeviceInfo:
    """Build consistent DeviceInfo across all Ensto BLE entity platforms."""
    name = manager.device_name or f"Ensto Thermostat {manager.mac_address}"
    sw_ver = getattr(manager, "sw_app_version", None) or getattr(manager, "sw_version", None)
    return DeviceInfo(
        identifiers={(DOMAIN, manager.mac_address)},
        name=name,
        manufacturer="Ensto",
        model=manager.model_number or "model name not available",
        sw_version=sw_ver,
        hw_version=getattr(manager, "hw_version", None),
    )


class EnstoBaseEntity(Entity):
    """Base entity class for Ensto BLE entities."""

    _attr_has_entity_name = True

    def __init__(self, manager) -> None:
        """Initialize the base entity."""
        self._manager = manager

    def _coordinator_lock(self):
        """Return the coordinator's update lock, or a no-op context manager."""
        coordinator = getattr(self._manager, "coordinator", None)
        if coordinator is not None and hasattr(coordinator, "lock"):
            return coordinator.lock
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def _action_session(self):
        """Manage on-demand BLE connection around entity write operations.

        In persistent mode (default), coordinator owns connection lifecycle so actions
        are never blocked behind background reconnects.
        """
        is_on_demand = getattr(self._manager, "connection_mode", None) == CONNECTION_MODE_ON_DEMAND
        if is_on_demand:
            await self._manager.ensure_connection(force=True)
        async with self._coordinator_lock():
            try:
                yield
            finally:
                if is_on_demand:
                    await self._manager.disconnect_session()

    @property
    def available(self) -> bool:
        """Return True if device is available and data is fresh."""
        coordinator = getattr(self._manager, "coordinator", None)
        if coordinator is not None and not coordinator.last_update_success:
            return False
        return getattr(self._manager, "available", True)

    async def async_added_to_hass(self) -> None:
        """Subscribe to connection state and coordinator updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"ensto_connection_state_{self._manager.mac_address}",
                self.async_write_ha_state,
            )
        )
        coordinator = getattr(self._manager, "coordinator", None)
        if coordinator is not None and hasattr(coordinator, "async_add_listener"):
            self.async_on_remove(
                coordinator.async_add_listener(self.async_write_ha_state)
            )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for Home Assistant device registry."""
        return _build_device_info(self._manager)


class EnstoCoordinatorEntity(CoordinatorEntity):
    """Base entity class for Ensto BLE entities backed by DataUpdateCoordinator."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator, manager) -> None:
        """Initialize the coordinator entity."""
        super().__init__(coordinator)
        self._manager = manager

    def _coordinator_lock(self):
        """Return the coordinator's update lock, or a no-op context manager."""
        if hasattr(self.coordinator, "lock"):
            return self.coordinator.lock
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def _action_session(self):
        """Manage on-demand BLE connection around entity write operations."""
        is_on_demand = getattr(self._manager, "connection_mode", None) == CONNECTION_MODE_ON_DEMAND
        if is_on_demand:
            await self._manager.ensure_connection(force=True)
        async with self._coordinator_lock():
            try:
                yield
            finally:
                if is_on_demand:
                    await self._manager.disconnect_session()

    @property
    def available(self) -> bool:
        """Return True if coordinator update succeeded and device is available."""
        return self.coordinator.last_update_success and getattr(self._manager, "available", True)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for Home Assistant device registry."""
        return _build_device_info(self._manager)


class EnstoConfigEntity(EnstoBaseEntity):
    """Base entity class for slow-changing configuration entities."""

    _attr_should_poll = False

    async def async_added_to_hass(self) -> None:
        """Subscribe to config cache and connection updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"ensto_config_updated_{self._manager.mac_address}",
                self.async_write_ha_state,
            )
        )
