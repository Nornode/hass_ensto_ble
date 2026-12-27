"""Storage management for Ensto BLE devices."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

# Version is incremented for breaking changes, minor version for non-breaking additions.
STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 2
STORAGE_KEY = "ensto_ble_devices"


class EnstoStorageManager:
    """Manage persistent Ensto device credentials and Bluetooth External Control targets."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize storage manager."""
        self.store: Store[dict[str, dict[str, Any]]] = Store(
            hass,
            STORAGE_VERSION,
            STORAGE_KEY,
            minor_version=STORAGE_MINOR_VERSION,
        )

    @staticmethod
    def _find_key(data: dict[str, Any], mac_address: str) -> str | None:
        """Find matching MAC key case-insensitively to preserve v0.6.x entries."""
        if mac_address in data:
            return mac_address
        target = mac_address.upper()
        for key in data:
            if key.upper() == target:
                return key
        return None

    async def async_save_device_data(self, mac_address: str, factory_reset_id: int) -> None:
        """Save Factory Reset ID for a device while preserving any other stored fields."""
        current_data = await self.store.async_load() or {}
        key = self._find_key(current_data, mac_address) or mac_address
        existing = dict(current_data.get(key) or {})
        existing["factory_reset_id"] = factory_reset_id
        current_data[key] = existing

        await self.store.async_save(current_data)
        _LOGGER.debug("Saved device credential metadata for %s", mac_address)

    async def async_load_device_data(self, mac_address: str) -> dict[str, Any] | None:
        """Load stored data for a device."""
        data = await self.store.async_load()
        if not data:
            return None
        key = self._find_key(data, mac_address)
        return data[key] if key is not None else None

    async def async_save_external_control_targets(
        self,
        mac_address: str,
        targets: dict[str, Any],
    ) -> None:
        """Persist Bluetooth External Control RAM targets for power-outage restoration."""
        current_data = await self.store.async_load() or {}
        key = self._find_key(current_data, mac_address) or mac_address
        existing = dict(current_data.get(key) or {})
        existing["external_control_bt"] = dict(targets)
        current_data[key] = existing
        await self.store.async_save(current_data)

    async def async_load_external_control_targets(
        self,
        mac_address: str,
    ) -> dict[str, Any] | None:
        """Load persisted Bluetooth External Control RAM targets."""
        record = await self.async_load_device_data(mac_address)
        if not record:
            return None
        ext = record.get("external_control_bt")
        return dict(ext) if isinstance(ext, dict) else None

    async def async_remove_device_data(self, mac_address: str) -> None:
        """Remove specific device data from storage."""
        try:
            current_data = await self.store.async_load() or {}
            key = self._find_key(current_data, mac_address)

            if key is not None:
                del current_data[key]
                if current_data:
                    await self.store.async_save(current_data)
                    _LOGGER.debug("Removed device data for %s, other devices remain", mac_address)
                else:
                    await self.store.async_remove()
                    _LOGGER.debug("Removed storage file %s as no devices remain", STORAGE_KEY)
            else:
                _LOGGER.debug("Device %s not found in storage", mac_address)
        except Exception as err:
            _LOGGER.error("Error removing device data for %s: %s", mac_address, err)
