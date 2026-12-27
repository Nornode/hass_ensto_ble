"""Button entities for Ensto BLE thermostats (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry
from .base_entity import EnstoConfigEntity
from .const import CONNECTION_MODE_ON_DEMAND, DEFAULT_KEEPALIVE_SECONDS
from .data_coordinator import standard_utc_offset

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Ensto BLE button entities."""
    manager = entry.runtime_data
    async_add_entities([EnstoSyncClockButton(manager)], False)


class EnstoSyncClockButton(EnstoConfigEntity, ButtonEntity):
    """Button to immediately synchronize the thermostat's UTC clock and timezone offset."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"
    _attr_name = "Sync clock"

    def __init__(self, manager) -> None:
        """Initialize the sync clock button."""
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_sync_clock"

    async def async_press(self) -> None:
        """Synchronize UTC clock and standard timezone offset on button press."""
        await self._manager.ensure_connection(force=True)
        async with self._coordinator_lock():
            try:
                ok = await self._manager.sync_date_and_time(drift_seconds=0.0, force=True)
                if not ok:
                    raise HomeAssistantError(
                        f"Failed to synchronize clock on {self._manager.device_name or self._manager.mac_address}"
                    )
                expected_offset = standard_utc_offset()
                dst = await self._manager.read_daylight_saving()
                if dst and dst.get("timezone_offset") != expected_offset:
                    await self._manager.write_daylight_saving(
                        enabled=dst["enabled"],
                        timezone_offset=expected_offset,
                    )
                async_dispatcher_send(
                    self.hass, f"ensto_datetime_update_{self._manager.mac_address}"
                )
            finally:
                if self._manager.connection_mode == CONNECTION_MODE_ON_DEMAND:
                    await self._manager.disconnect_session()

        if self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()
