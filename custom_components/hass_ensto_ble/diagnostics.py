"""Diagnostics support for Hass Ensto BLE (v1.0.0)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import EnstoConfigEntry

TO_REDACT = {
    "factory_reset_id",
    "reset_id",
    "pin",
}


def _json_safe(value: Any) -> Any:
    """Convert non-JSON types (bytes, datetime, sets) into JSON-serializable primitives."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items() if k != "raw_data"}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_json_safe(item) for item in value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for an Ensto BLE thermostat config entry."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()

    adv = manager.last_advertisement
    adv_dict = None
    if adv is not None:
        adv_dict = {
            "model_raw": adv.model_raw,
            "model_normalized": adv.model_normalized,
            "pairing_state": adv.pairing_state,
            "operating_mode": adv.operating_mode,
            "operating_mode_name": adv.operating_mode_name,
            "external_control_status": adv.external_control_status,
            "external_control_status_name": adv.external_control_status_name,
            "is_legacy_format": adv.is_legacy,
            "is_ota": adv.is_ota,
        }

    payload = {
        "entry": {
            "version": entry.version,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "device": {
            "device_name": manager.device_name,
            "model_number": manager.model_number,
            "model_family": manager.model_profile.family,
            "sw_version_raw": manager.sw_version,
            "sw_version_parts": manager.sw_version_info,
            "hw_version": manager.hw_version,
            "manufacturing_date": manager.manufacturing_date,
            "supports_external_control": manager.supports_external_control(),
            "supports_primary_secondary": manager.supports_primary_secondary(),
            "is_secondary_in_group": manager.is_secondary_in_group(),
            "supported_heating_modes": manager.get_supported_heating_modes(),
            "connection_mode": manager.connection_mode,
            "scan_interval_seconds": manager.scan_interval_seconds,
            "is_connected": bool(manager.client and getattr(manager.client, "is_connected", False)),
            "is_authenticated": manager._authenticated,
            "discovered_services": sorted(manager._discovered_service_uuids),
            "discovered_characteristics": sorted(manager._discovered_char_uuids),
        },
        "last_advertisement": adv_dict,
        "real_time_data": _json_safe(coordinator.data),
        "cached_configuration": _json_safe(manager.config_data),
    }

    return async_redact_data(payload, TO_REDACT)
