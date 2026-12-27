"""The Ensto BLE integration (v1.0.0)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import (
    CONF_ADAPTER_SOURCE,
    CONF_CONNECTION_MODE,
    CONF_CURRENCY,
    CONF_MAC_ADDRESS,
    CONNECTION_MODE_ON_DEMAND,
    DAY_NAMES,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_CURRENCY,
    DOMAIN,
    EXT_MODE_OFF,
    LEGACY_CONF_CURRENCY,
)
from .data_coordinator import standard_utc_offset
from .ensto_thermostat_manager import EnstoThermostatManager
from .storage_manager import EnstoStorageManager

_LOGGER = logging.getLogger(__name__)

type EnstoConfigEntry = ConfigEntry[EnstoThermostatManager]

PLATFORMS = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.DATETIME,
    Platform.BUTTON,
]

SERVICE_SET_DEVICE_TIME = "set_device_time"
SERVICE_GET_CALENDAR_DAY = "get_calendar_day"
SERVICE_SET_CALENDAR_DAY = "set_calendar_day"
SERVICE_GET_WEEKLY_SCHEDULE = "get_weekly_schedule"
SERVICE_SET_WEEKLY_SCHEDULE = "set_weekly_schedule"
SERVICE_GET_MONITORING_HISTORY = "get_monitoring_history"
SERVICE_LIST_SECONDARIES = "list_secondaries"

ALL_SERVICES = (
    SERVICE_SET_DEVICE_TIME,
    SERVICE_GET_CALENDAR_DAY,
    SERVICE_SET_CALENDAR_DAY,
    SERVICE_GET_WEEKLY_SCHEDULE,
    SERVICE_SET_WEEKLY_SCHEDULE,
    SERVICE_GET_MONITORING_HISTORY,
    SERVICE_LIST_SECONDARIES,
)

PROGRAM_SLOT_SCHEMA = vol.Schema(
    {
        vol.Required("start_hour"): vol.Range(min=0, max=23),
        vol.Required("start_minute"): vol.Range(min=0, max=59),
        vol.Required("end_hour"): vol.Range(min=0, max=23),
        vol.Required("end_minute"): vol.Range(min=0, max=59),
        vol.Required("temp_offset"): vol.All(vol.Coerce(float), vol.Range(min=-20.0, max=20.0)),
        vol.Required("power_offset"): vol.All(vol.Coerce(int), vol.Range(min=-100, max=100)),
        vol.Required("enabled"): bool,
    }
)

TARGET_ONLY_SCHEMA = vol.Schema({}, extra=vol.ALLOW_EXTRA)

GET_DAY_SCHEMA = vol.Schema(
    {
        vol.Required("day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
    },
    extra=vol.ALLOW_EXTRA,
)

SET_DAY_SCHEMA = vol.Schema(
    {
        vol.Required("day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
        vol.Required("programs"): vol.All(vol.Length(max=6), [PROGRAM_SLOT_SCHEMA]),
    },
    extra=vol.ALLOW_EXTRA,
)

DAY_NAME_TO_NUM = {name.lower(): num for num, name in DAY_NAMES.items()}

SET_WEEKLY_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional("name"): vol.All(str, vol.Length(max=59)),
        vol.Optional("days"): dict,
    },
    extra=vol.ALLOW_EXTRA,
)


def get_entry_currency(entry: ConfigEntry) -> int:
    """Resolve configured currency code from options, v2 data, or v1 legacy data."""
    if CONF_CURRENCY in entry.options:
        return int(entry.options[CONF_CURRENCY])
    if CONF_CURRENCY in entry.data:
        return int(entry.data[CONF_CURRENCY])
    if LEGACY_CONF_CURRENCY in entry.data:
        return int(entry.data[LEGACY_CONF_CURRENCY])
    return DEFAULT_CURRENCY


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate v1 (0.6.x) config entries and entity registry cleanly to v2 (1.0.0)."""
    _LOGGER.info(
        "Migrating Hass Ensto BLE config entry %s from version %s",
        config_entry.entry_id,
        config_entry.version,
    )

    if config_entry.version == 1:
        new_data = dict(config_entry.data)
        currency = new_data.pop(
            LEGACY_CONF_CURRENCY, new_data.get(CONF_CURRENCY, DEFAULT_CURRENCY)
        )
        new_data[CONF_CURRENCY] = currency
        new_data.setdefault(CONF_ADAPTER_SOURCE, "auto")
        new_data.setdefault(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE)

        mac = new_data.get(CONF_MAC_ADDRESS, "")
        unique_id = config_entry.unique_id or mac

        # Remove replaced v0.6.x 'True'/'False' string state sensors so they don't linger
        # alongside the new binary_sensor.heating and binary_sensor.boost entities.
        if mac:
            ent_reg = er.async_get(hass)
            formatted_mac = dr.format_mac(mac)
            for legacy_suffix in ("relay_state", "boost_state"):
                legacy_entity_id = ent_reg.async_get_entity_id(
                    "sensor", DOMAIN, f"{formatted_mac}_{legacy_suffix}"
                )
                if legacy_entity_id:
                    _LOGGER.info("Removing obsolete v0.6.x entity %s during v2 migration", legacy_entity_id)
                    ent_reg.async_remove(legacy_entity_id)

        new_options = dict(config_entry.options)
        new_options.setdefault(CONF_ADAPTER_SOURCE, new_data[CONF_ADAPTER_SOURCE])
        new_options.setdefault(CONF_CURRENCY, currency)
        new_options.setdefault(CONF_CONNECTION_MODE, new_data[CONF_CONNECTION_MODE])

        hass.config_entries.async_update_entry(
            config_entry,
            data=new_data,
            options=new_options,
            unique_id=unique_id,
            version=2,
        )
        _LOGGER.info("Migrated Hass Ensto BLE config entry %s to version 2", config_entry.entry_id)

    return True


def _resolve_target_managers(
    hass: HomeAssistant,
    call: ServiceCall,
) -> list[EnstoThermostatManager]:
    """Resolve target EnstoThermostatManager instances from device_id, entity_id, or legacy target."""
    raw_device_ids: list[str] = []
    raw_entity_ids: list[str] = []

    for key in ("device_id", "target"):
        val = call.data.get(key)
        if isinstance(val, str):
            raw_device_ids.append(val)
        elif isinstance(val, list):
            raw_device_ids.extend(str(item) for item in val)
        elif isinstance(val, dict):
            if "device_id" in val:
                d_val = val["device_id"]
                raw_device_ids.extend([d_val] if isinstance(d_val, str) else list(d_val))
            if "entity_id" in val:
                e_val = val["entity_id"]
                raw_entity_ids.extend([e_val] if isinstance(e_val, str) else list(e_val))

    e_direct = call.data.get("entity_id")
    if isinstance(e_direct, str):
        raw_entity_ids.append(e_direct)
    elif isinstance(e_direct, list):
        raw_entity_ids.extend(str(item) for item in e_direct)

    ent_reg = er.async_get(hass)
    for entity_id in raw_entity_ids:
        ent_entry = ent_reg.async_get(entity_id)
        if ent_entry and ent_entry.device_id:
            raw_device_ids.append(ent_entry.device_id)

    if not raw_device_ids:
        raise ServiceValidationError("No target Ensto BLE device or entity specified")

    dev_reg = dr.async_get(hass)
    managers: list[EnstoThermostatManager] = []
    seen_entries: set[str] = set()

    for device_id in raw_device_ids:
        device_entry = dev_reg.async_get(device_id)
        if not device_entry:
            raise ServiceValidationError(f"Device {device_id} not found")

        entry_ids = list(getattr(device_entry, "config_entries", []) or [])
        single_id = getattr(device_entry, "primary_config_entry", None) or getattr(
            device_entry, "config_entry_id", None
        )
        if single_id and single_id not in entry_ids:
            entry_ids.insert(0, single_id)

        matched_entry: ConfigEntry | None = None
        for cid in entry_ids:
            candidate = hass.config_entries.async_get_entry(cid)
            if candidate and candidate.domain == DOMAIN:
                matched_entry = candidate
                break

        if matched_entry is None or matched_entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(f"Device {device_id} is disabled or not loaded")

        if matched_entry.entry_id not in seen_entries:
            seen_entries.add(matched_entry.entry_id)
            managers.append(matched_entry.runtime_data)

    return managers


async def _run_with_manager_session(manager: EnstoThermostatManager, coro_fn):
    """Ensure connection, acquire coordinator lock for action, and release session if on-demand."""
    coordinator = manager.get_real_time_coordinator()
    await manager.ensure_connection(force=True)
    async with coordinator.lock:
        try:
            return await coro_fn()
        finally:
            if manager.connection_mode == CONNECTION_MODE_ON_DEMAND:
                await manager.disconnect_session()


def _register_services(hass: HomeAssistant) -> None:
    """Register domain actions once."""

    async def handle_set_device_time(call: ServiceCall) -> None:
        managers = _resolve_target_managers(hass, call)
        expected_offset = standard_utc_offset()
        for manager in managers:
            async def _sync(mgr: EnstoThermostatManager = manager) -> None:
                ok = await mgr.sync_date_and_time(drift_seconds=0.0, force=True)
                if not ok:
                    raise HomeAssistantError(
                        f"Failed to synchronize UTC clock on {mgr.device_name or mgr.mac_address}"
                    )
                dst = await mgr.read_daylight_saving()
                if dst and dst.get("timezone_offset") != expected_offset:
                    await mgr.write_daylight_saving(
                        enabled=dst["enabled"],
                        timezone_offset=expected_offset,
                    )

            await _run_with_manager_session(manager, _sync)
            await manager.get_real_time_coordinator().async_request_refresh()

    async def handle_get_calendar_day(call: ServiceCall) -> ServiceResponse:
        managers = _resolve_target_managers(hass, call)
        day = int(call.data["day"])
        results: dict[str, Any] = {}

        for manager in managers:
            result = await _run_with_manager_session(
                manager, lambda mgr=manager: mgr.read_calendar_day(day)
            )
            if not result:
                raise HomeAssistantError(
                    f"Could not read schedule day {day} from {manager.device_name or manager.mac_address}"
                )
            enabled_programs = [p for p in result["programs"] if p["enabled"]]
            _LOGGER.info(
                "Read schedule day %d (%s) from %s (%s): %d active slots",
                day,
                result.get("day_name"),
                manager.device_name or "Thermostat",
                manager.mac_address,
                len(enabled_programs),
            )
            results[manager.mac_address] = result

        return next(iter(results.values())) if len(results) == 1 else {"devices": results}

    async def handle_set_calendar_day(call: ServiceCall) -> None:
        managers = _resolve_target_managers(hass, call)
        day = int(call.data["day"])
        programs = call.data["programs"]

        for manager in managers:
            ok = await _run_with_manager_session(
                manager, lambda mgr=manager: mgr.write_calendar_day(day, programs)
            )
            if not ok:
                raise HomeAssistantError(
                    f"Could not write schedule day {day} to {manager.device_name or manager.mac_address}"
                )

    async def handle_get_weekly_schedule(call: ServiceCall) -> ServiceResponse:
        managers = _resolve_target_managers(hass, call)
        results: dict[str, Any] = {}
        for manager in managers:
            sched = await _run_with_manager_session(manager, manager.read_weekly_schedule)
            if sched is None:
                raise HomeAssistantError(
                    f"Could not read weekly schedule from {manager.device_name or manager.mac_address}"
                )
            results[manager.mac_address] = sched
        return next(iter(results.values())) if len(results) == 1 else {"devices": results}

    async def handle_set_weekly_schedule(call: ServiceCall) -> None:
        managers = _resolve_target_managers(hass, call)
        name = call.data.get("name")
        raw_days = call.data.get("days") or {}
        parsed_days: dict[int, list[dict[str, Any]]] = {}

        for key, slots in raw_days.items():
            if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
                day_num = int(key)
            elif isinstance(key, str) and key.lower() in DAY_NAME_TO_NUM:
                day_num = DAY_NAME_TO_NUM[key.lower()]
            else:
                raise ServiceValidationError(f"Invalid schedule day key '{key}' (use 1..7 or monday..sunday)")
            if not (1 <= day_num <= 7):
                raise ServiceValidationError(f"Schedule day must be 1..7, got {day_num}")
            validated_slots = [PROGRAM_SLOT_SCHEMA(slot) for slot in slots]
            if len(validated_slots) > 6:
                raise ServiceValidationError(f"Day {key} exceeds maximum of 6 slots")
            parsed_days[day_num] = validated_slots

        if name is None and not parsed_days:
            raise ServiceValidationError("Provide at least 'name' or 'days' to write")

        for manager in managers:
            ok = await _run_with_manager_session(
                manager,
                lambda mgr=manager: mgr.write_weekly_schedule(name=name, days=parsed_days),
            )
            if not ok:
                raise HomeAssistantError(
                    f"Could not write weekly schedule to {manager.device_name or manager.mac_address}"
                )

    async def handle_get_monitoring_history(call: ServiceCall) -> ServiceResponse:
        managers = _resolve_target_managers(hass, call)
        results: dict[str, Any] = {}
        for manager in managers:
            async def _fetch_history(mgr: EnstoThermostatManager = manager) -> dict[str, Any]:
                pc = await mgr.read_power_consumption()
                md = await mgr.read_monitoring_data()
                hourly_25h = [
                    {"time": m["timestamp"].isoformat(), "ratio": m["ratio"]}
                    for m in (pc.get("measurements", []) if pc else [])
                ]
                return {
                    "last_25_hours": hourly_25h,
                    "last_8_days": md.get("daily_power", []) if md else [],
                    "last_13_months": md.get("monthly_power", []) if md else [],
                    "hourly_temperatures": md.get("temperature_history", []) if md else [],
                }

            results[manager.mac_address] = await _run_with_manager_session(manager, _fetch_history)
        return next(iter(results.values())) if len(results) == 1 else {"devices": results}

    async def handle_list_secondaries(call: ServiceCall) -> ServiceResponse:
        managers = _resolve_target_managers(hass, call)
        results: dict[str, Any] = {}
        for manager in managers:
            group_info = await _run_with_manager_session(manager, manager.read_secondary_devices)
            if group_info is None:
                raise HomeAssistantError(
                    f"Could not read primary-secondary group data from {manager.device_name or manager.mac_address}"
                )
            results[manager.mac_address] = group_info
        return next(iter(results.values())) if len(results) == 1 else {"devices": results}

    if not hass.services.has_service(DOMAIN, SERVICE_SET_DEVICE_TIME):
        hass.services.async_register(
            DOMAIN, SERVICE_SET_DEVICE_TIME, handle_set_device_time, schema=TARGET_ONLY_SCHEMA
        )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_CALENDAR_DAY):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_CALENDAR_DAY,
            handle_get_calendar_day,
            schema=GET_DAY_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_SET_CALENDAR_DAY):
        hass.services.async_register(
            DOMAIN, SERVICE_SET_CALENDAR_DAY, handle_set_calendar_day, schema=SET_DAY_SCHEMA
        )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_WEEKLY_SCHEDULE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_WEEKLY_SCHEDULE,
            handle_get_weekly_schedule,
            schema=TARGET_ONLY_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_SET_WEEKLY_SCHEDULE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_WEEKLY_SCHEDULE,
            handle_set_weekly_schedule,
            schema=SET_WEEKLY_SCHEDULE_SCHEMA,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_MONITORING_HISTORY):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_MONITORING_HISTORY,
            handle_get_monitoring_history,
            schema=TARGET_ONLY_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_LIST_SECONDARIES):
        hass.services.async_register(
            DOMAIN,
            SERVICE_LIST_SECONDARIES,
            handle_list_secondaries,
            schema=TARGET_ONLY_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )


async def _async_options_updated(hass: HomeAssistant, entry: EnstoConfigEntry) -> None:
    """Reload config entry when user updates options."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: EnstoConfigEntry) -> bool:
    """Set up Ensto BLE from a config entry."""
    if entry.unique_id is None:
        hass.config_entries.async_update_entry(entry, unique_id=entry.data[CONF_MAC_ADDRESS])

    adapter_source = entry.options.get(
        CONF_ADAPTER_SOURCE, entry.data.get(CONF_ADAPTER_SOURCE, "auto")
    )
    connection_mode = entry.options.get(
        CONF_CONNECTION_MODE, entry.data.get(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE)
    )
    config_currency = get_entry_currency(entry)

    manager: EnstoThermostatManager | None = None
    try:
        manager = EnstoThermostatManager(
            hass,
            entry.data[CONF_MAC_ADDRESS],
            adapter_source=adapter_source,
            connection_mode=connection_mode,
        )
        manager.config_entry = entry

        manager.setup()
        await manager.ensure_connection(force=True)

        entry.runtime_data = manager

        manager.sw_version = await manager.read_software_revision()
        manager.hw_version = await manager.read_hardware_revision()
        await manager.read_manufacturing_date()
        if manager.sw_version is None:
            raise ConfigEntryNotReady("Could not read firmware version from thermostat")

        # Initialize device currency if changed, preserving the price stored on the device
        try:
            current_eu = await manager.read_energy_unit()
            if current_eu is not None and current_eu["currency_code"] != config_currency:
                await manager.write_energy_unit(config_currency, current_eu["price"])
        except Exception as err:
            _LOGGER.warning("Failed to initialize device currency: %s", err)

        coordinator = manager.get_real_time_coordinator()
        await coordinator.async_config_entry_first_refresh()

        title = f"{manager.model_number or 'Ensto'} {manager.device_name or entry.data[CONF_MAC_ADDRESS]}"
        hass.config_entries.async_update_entry(entry, title=title)

        _register_services(hass)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_options_updated))
        return True

    except ConfigEntryAuthFailed:
        if manager is not None:
            await manager.cleanup()
        raise
    except Exception as ex:
        _LOGGER.error("Error setting up Ensto BLE: %s", ex)
        if manager is not None:
            await manager.cleanup()
        raise ConfigEntryNotReady from ex


async def async_unload_entry(hass: HomeAssistant, entry: EnstoConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        manager = entry.runtime_data
        await manager.cleanup()

    remaining_entries = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
    ]
    if not remaining_entries:
        for service_name in ALL_SERVICES:
            if hass.services.has_service(DOMAIN, service_name):
                hass.services.async_remove(DOMAIN, service_name)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: EnstoConfigEntry) -> None:
    """Release Bluetooth External Control cleanly (Section 10.7) and delete stored credentials."""
    mac = entry.data.get(CONF_MAC_ADDRESS)
    storage_manager = EnstoStorageManager(hass)
    if mac:
        stored_ext = await storage_manager.async_load_external_control_targets(mac)
        if stored_ext and stored_ext.get("flags_bt", EXT_MODE_OFF) != EXT_MODE_OFF:
            adapter = entry.options.get(
                CONF_ADAPTER_SOURCE, entry.data.get(CONF_ADAPTER_SOURCE, "auto")
            )
            mgr = EnstoThermostatManager(hass, mac, adapter_source=adapter)
            mgr.setup()
            with contextlib.suppress(Exception):
                async with asyncio.timeout(15):
                    await mgr.ensure_connection(force=True)
                    await mgr.release_bt_external_control()
            await mgr.cleanup()

        await storage_manager.async_remove_device_data(mac)
