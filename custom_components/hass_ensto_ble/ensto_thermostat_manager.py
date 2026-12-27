"""BLE GATT client and state manager for Ensto BLE thermostats (v1.0.0)."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import random
import time
from typing import Any, Optional

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    ADAPTIVE_TEMPERATURE_CONTROL_UUID,
    ALL_MANUFACTURER_IDS,
    BOOST_UUID,
    CALENDAR_CONTROL_UUID,
    CALENDAR_DAY_UUID,
    CALENDAR_MODE_UUID,
    CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID,
    CHILD_LOCK_UUID,
    CONNECTION_MODE_ON_DEMAND,
    CONNECTION_MODE_PERSISTENT,
    CONTROLLER_ID_HA,
    CONTROLLER_ID_NONE,
    CURRENCY_MAP,
    CURRENCY_SYMBOLS,
    DATE_AND_TIME_UUID,
    DAY_NAMES,
    DAYLIGHT_SAVING_UUID,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_KEEPALIVE_SECONDS,
    DEFAULT_ON_DEMAND_SECONDS,
    DEVICE_NAME_UUID,
    DOMAIN,
    ENERGY_UNIT_UUID,
    EXT_MODE_ABSOLUTE,
    EXT_MODE_OFF,
    EXT_MODE_RELATIVE,
    EXTERNAL_CONTROL_MODES,
    EXTERNAL_CONTROL_UUID,
    FACTORY_RESET_ID_UUID,
    FLOOR_AREA_UUID,
    FLOOR_LIMITS_UUID,
    FLOOR_SENSOR_TYPE_UUID,
    HARDWARE_REVISION_UUID,
    HEATING_MODE_COMBINATION,
    HEATING_MODE_FLOOR,
    HEATING_MODE_POWER,
    HEATING_MODE_ROOM,
    HEATING_MODE_UUID,
    HEATING_POWER_UUID,
    LED_BRIGHTNESS_UUID,
    MANUFACTURING_DATE_UUID,
    MODE_MAP,
    MODEL_NUMBER_UUID,
    MONITORING_DATA_UUID,
    OPERATING_MODE_ORPHAN,
    OPERATING_MODE_SECONDARY,
    POWER_CONTROL_CYCLE_UUID,
    PRIMARY_CONTROL_DATA_UUID,
    PRIMARY_SECONDARY_SERVICE_UUID,
    REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID,
    SECONDARY_DEVICE_RECORD_UUID,
    SOFTWARE_REVISION_UUID,
    VACATION_TIME_UUID,
)
from .data_coordinator import EnstoDataUpdateCoordinator
from .protocol import (
    ModelProfile,
    ParsedAdvertisement,
    SegmentError,
    decode_calendar_day_record,
    decode_child_lock,
    decode_external_control,
    decode_factory_reset_id,
    decode_floor_sensor_config,
    decode_hardware_revision,
    decode_led_brightness,
    decode_manufacturing_date,
    decode_monitoring_data,
    decode_power_consumption,
    decode_primary_control_data,
    decode_real_time_indication,
    decode_room_calibration_and_limits,
    decode_schedule_name,
    decode_secondary_device_record,
    decode_software_revision,
    encode_calendar_day_record,
    encode_child_lock,
    encode_external_control,
    encode_floor_sensor_offset_update,
    encode_led_brightness,
    encode_room_calibration_and_limits,
    encode_room_calibration_only,
    encode_schedule_name,
    get_model_profile,
    parse_advertisement,
    parse_firmware_tuple,
    reassemble_segments,
    segment_payload,
)
from .storage_manager import EnstoStorageManager

_LOGGER = logging.getLogger(__name__)

# Upper bound for packets in one split read; 891B monitoring data at MTU=23 needs ~47 packets.
MAX_SPLIT_PACKETS = 100
SPLIT_OPERATION_TIMEOUT = 30.0
CLOCK_SYNC_RETRY_DELAY = 600


class EnstoPairingRequiredError(HomeAssistantError):
    """Raised when reading Factory Reset ID returns 0 (device not in pairing mode)."""


class EnstoSecondaryWriteBlockedError(HomeAssistantError):
    """Raised when External Control write is attempted on a secondary group member."""


def _build_client_class(
    preferred_sources: set[str],
    excluded_sources: set[str],
) -> type[BleakClientWithServiceCache]:
    """Build a BleakClientWithServiceCache subclass honoring pinned/excluded HA scanners.

    Home Assistant's HaBleakClientWrapper discards the BLEDevice passed to __init__ and
    re-selects the highest-RSSI scanner inside _async_get_best_available_backend_and_device.
    Overriding that hook ensures pinned adapters and unbonded-adapter exclusions actually take effect.
    """
    if not preferred_sources and not excluded_sources:
        return BleakClientWithServiceCache

    class _EnstoBleakClient(BleakClientWithServiceCache):
        def _async_get_best_available_backend_and_device(self, manager):  # type: ignore[override]
            getter = getattr(self, "_async_get_backend_for_ble_device", None)
            addr = getattr(self, "_HaBleakClientWrapper__address", None)
            if callable(getter) and addr and hasattr(manager, "async_scanner_devices_by_address"):
                candidates = list(manager.async_scanner_devices_by_address(addr, True))
                candidates.sort(
                    key=lambda x: getattr(getattr(x, "advertisement", None), "rssi", -127),
                    reverse=True,
                )
                if preferred_sources:
                    for cand in candidates:
                        src, aliases = EnstoThermostatManager._extract_adapter_sources(cand)
                        if preferred_sources & (aliases | {src}):
                            if backend := getter(manager, cand.scanner, cand.ble_device):
                                return backend
                for cand in candidates:
                    src, aliases = EnstoThermostatManager._extract_adapter_sources(cand)
                    if not (excluded_sources & (aliases | {src})):
                        if backend := getter(manager, cand.scanner, cand.ble_device):
                            return backend
            return super()._async_get_best_available_backend_and_device(manager)

    return _EnstoBleakClient


class EnstoThermostatManager:
    """Manage BLE connectivity, authentication, caching, and GATT operations."""

    def __init__(
        self,
        hass: HomeAssistant,
        mac_address: str,
        adapter_source: str = "auto",
        connection_mode: str = DEFAULT_CONNECTION_MODE,
        scan_interval_seconds: int | None = None,
    ) -> None:
        """Initialize the manager."""
        self.hass = hass
        self.mac_address = mac_address
        self.adapter_source = adapter_source
        self.connection_mode = connection_mode
        if scan_interval_seconds is not None:
            self.scan_interval_seconds = scan_interval_seconds
        elif connection_mode == CONNECTION_MODE_ON_DEMAND:
            self.scan_interval_seconds = DEFAULT_ON_DEMAND_SECONDS
        else:
            self.scan_interval_seconds = DEFAULT_KEEPALIVE_SECONDS

        self._fallback_active_until: float = 0
        self._last_successful_read: Optional[float] = None
        self._gatt_lock = asyncio.Lock()
        self.client: Optional[BleakClient] = None
        self._connect_lock = asyncio.Lock()
        self.scanner = None
        self._unsub_adv_callback = None
        self.last_advertisement: ParsedAdvertisement | None = None

        self.storage_manager = EnstoStorageManager(hass)
        self.model_number: str | None = None
        self.device_name: str | None = None
        self.sw_version: str | None = None
        self.sw_version_info: dict[str, str | None] = {}
        self.hw_version: str | None = None
        self.manufacturing_date: str | None = None
        self.config_entry = None
        self.coordinator: EnstoDataUpdateCoordinator | None = None

        self._discovered_service_uuids: set[str] = set()
        self._discovered_char_uuids: set[str] = set()

        self.config_data: dict[str, Any] = {
            "boost": None,
            "heating_mode": None,
            "power_control_cycle": None,
            "adaptive_temp": None,
            "daylight_saving": None,
            "floor_limits": None,
            "floor_sensor_type": None,
            "calibration": None,
            "calibration_and_limits": None,
            "heating_power": None,
            "floor_area": None,
            "energy_unit": None,
            "vacation_time": None,
            "calendar_mode": None,
            "led_brightness": None,
            "child_lock": None,
            "external_control": None,
            "force_control": None,
            "primary_control": None,
        }
        self.connected_at: Optional[float] = None
        self._authenticated = False
        self._has_connected_once: bool = False
        self._stale_client: Optional[BleakClient] = None
        self._clock_sync_failed_at: Optional[float] = None
        self._failed_connect_count: int = 0
        self._reconnect_backoff_until: float = 0.0

        # Share adapter failure/bond memory across ConfigEntryNotReady retries and reloads
        adapter_cache: dict[str, Any] = {}
        if hass is not None and hasattr(hass, "data") and isinstance(hass.data, dict) and mac_address:
            adapter_cache = hass.data.setdefault(f"{DOMAIN}_adapter_state", {}).setdefault(
                mac_address.upper(), {"failed": {}, "last_good": None, "not_found_count": 0}
            )
        self._adapter_cache = adapter_cache
        self._failed_adapters: dict[str, float] = adapter_cache.get("failed", {})
        self._last_good_adapter_source: str | None = adapter_cache.get("last_good")
        self._last_selected_adapter_source: str | None = None

    @property
    def model_profile(self) -> ModelProfile:
        """Return static capability profile for the connected thermostat model."""
        return get_model_profile(self.model_number)

    @property
    def sw_app_version(self) -> str | None:
        """Return clean application firmware version (e.g. '1.14.0')."""
        if self.sw_version_info and self.sw_version_info.get("app_version"):
            return self.sw_version_info["app_version"]
        if self.sw_version:
            return self.sw_version.split(";", 1)[0].strip()
        return None

    @property
    def is_ota_mode(self) -> bool:
        """Return True if advertisement indicates firmware update (OTA) mode."""
        return bool(self.last_advertisement and self.last_advertisement.is_ota)

    @property
    def available(self) -> bool:
        """Return True if device is available and data is fresh."""
        if self.is_ota_mode:
            return False

        if self.connection_mode == CONNECTION_MODE_ON_DEMAND:
            if not self._has_connected_once:
                return False
            if self._last_successful_read is not None:
                stale_limit = max(360, self.scan_interval_seconds * 3)
                if time.monotonic() - self._last_successful_read > stale_limit:
                    return False
            return True

        if not self._authenticated or self.client is None or not self.client.is_connected:
            return False
        if self._last_successful_read is not None:
            if time.monotonic() - self._last_successful_read > 180:
                return False
        return True

    def get_supported_heating_modes(self) -> list[int]:
        """Return sorted supported heating mode numbers (Setpoint Limits > Model Profile)."""
        cal = self.config_data.get("calibration_and_limits")
        if isinstance(cal, dict) and cal.get("supported_modes"):
            return sorted(cal["supported_modes"])
        return sorted(self.model_profile.supported_modes)

    def get_mode_setpoint_limits(self, mode_number: int) -> tuple[float, float]:
        """Return active (min, max) setpoint limits for a heating mode."""
        key_map = {
            HEATING_MODE_FLOOR: "floor",
            HEATING_MODE_ROOM: "room",
            HEATING_MODE_COMBINATION: "combination",
            HEATING_MODE_POWER: "power",
        }
        cal = self.config_data.get("calibration_and_limits")
        key = key_map.get(mode_number)
        if key and isinstance(cal, dict):
            lim = (cal.get("limits") or {}).get(key)
            if isinstance(lim, dict) and lim.get("min") is not None and lim.get("max") is not None:
                return (float(lim["min"]), float(lim["max"]))

        profile = self.model_profile
        if mode_number == HEATING_MODE_FLOOR:
            return (profile.floor_min_c, profile.floor_max_c)
        if mode_number in (HEATING_MODE_ROOM, HEATING_MODE_COMBINATION):
            return (profile.room_min_c, profile.room_max_c)
        return (0.0, 100.0)

    def is_secondary_in_group(self) -> bool:
        """Return True if thermostat is a Secondary or Orphan in a primary-secondary group."""
        if self.last_advertisement and self.last_advertisement.operating_mode in (
            OPERATING_MODE_SECONDARY,
            OPERATING_MODE_ORPHAN,
        ):
            return True
        pc = self.config_data.get("primary_control")
        if isinstance(pc, dict) and pc.get("is_secondary_or_orphan"):
            return True
        ec = self.config_data.get("external_control")
        if isinstance(ec, dict) and ec.get("is_group_secondary_controller"):
            return True
        return False

    def supports_external_control(self) -> bool:
        """Return True if device supports 19-byte External Control (Section 10.1: FW >= 1.7)."""
        if parse_firmware_tuple(self.sw_version) < (1, 7, 0):
            return False
        if self._discovered_char_uuids:
            return EXTERNAL_CONTROL_UUID.lower() in self._discovered_char_uuids
        return True

    def supports_primary_secondary(self) -> bool:
        """Return True if device supports Primary-Secondary groups (ELTE6/EPHE5 FW >= 1.10.2)."""
        if not self.model_profile.supports_groups:
            return False
        if self._discovered_service_uuids:
            return PRIMARY_SECONDARY_SERVICE_UUID.lower() in self._discovered_service_uuids
        return parse_firmware_tuple(self.sw_version) >= (1, 10, 2)

    def get_real_time_coordinator(self) -> EnstoDataUpdateCoordinator:
        """Return or create the DataUpdateCoordinator for this thermostat."""
        if not self.coordinator:
            self.coordinator = EnstoDataUpdateCoordinator(
                self.hass, self, config_entry=self.config_entry
            )
        return self.coordinator

    def setup(self) -> None:
        """Set up Bluetooth scanner and passive advertisement listener."""
        self.scanner = bluetooth.async_get_scanner(self.hass)
        if (
            self.mac_address
            and self._unsub_adv_callback is None
            and hasattr(bluetooth, "async_register_callback")
            and callable(getattr(bluetooth, "async_register_callback", None))
        ):
            try:
                matcher = {"address": self.mac_address}
                self._unsub_adv_callback = bluetooth.async_register_callback(
                    self.hass,
                    self._handle_bluetooth_advertisement,
                    matcher,
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            except Exception as err:
                _LOGGER.debug("Passive advertisement callback unavailable for %s: %s", self.mac_address, err)

    @callback
    def _handle_bluetooth_advertisement(self, service_info: Any, _change: Any) -> None:
        """Track operating mode, external control status, and OTA state from advertisements."""
        mdata = getattr(service_info, "manufacturer_data", None)
        name = getattr(service_info, "name", None)
        parsed = parse_advertisement(mdata, name)
        if parsed is not None:
            self.last_advertisement = parsed
            async_dispatcher_send(self.hass, f"ensto_connection_state_{self.mac_address}")

    async def initialize(self) -> None:
        """Initialize the connection."""
        await self.connect()

    async def disconnect_session(self) -> None:
        """Disconnect active BLE session cleanly (used by connect-on-demand mode)."""
        await self._disconnect_stale_client()
        client, self.client = self.client, None
        self._authenticated = False
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=10)
            except Exception as err:
                _LOGGER.debug("Error disconnecting session for %s: %s", self.mac_address, err)

    async def cleanup(self) -> None:
        """Unsubscribe listeners and disconnect BLE client."""
        if self._unsub_adv_callback is not None:
            try:
                if callable(self._unsub_adv_callback):
                    self._unsub_adv_callback()
            except Exception:
                pass
            self._unsub_adv_callback = None

        await self._disconnect_stale_client()
        try:
            if self.client:
                await self.client.disconnect()
        except Exception as err:
            _LOGGER.debug("Error during cleanup disconnect: %s", err)
        finally:
            self.client = None
            self._authenticated = False

    def _record_discovered_services(self) -> None:
        """Cache discovered GATT service and characteristic UUIDs (Section 12)."""
        self._discovered_service_uuids.clear()
        self._discovered_char_uuids.clear()
        services = getattr(self.client, "services", None)
        if services is None:
            return
        try:
            for service in services:
                s_uuid = getattr(service, "uuid", None)
                if isinstance(s_uuid, str):
                    self._discovered_service_uuids.add(s_uuid.lower())
                for char in getattr(service, "characteristics", []) or []:
                    c_uuid = getattr(char, "uuid", None)
                    if isinstance(c_uuid, str):
                        self._discovered_char_uuids.add(c_uuid.lower())
        except TypeError:
            # Mocked client where .services is a non-iterable MagicMock
            return

    @staticmethod
    def _extract_adapter_sources(scanner_dev) -> tuple[str, set[str]]:
        """Extract canonical adapter source and all matching aliases for a scanner device."""
        aliases: set[str] = set()
        canonical: str | None = None

        scanner = getattr(scanner_dev, "scanner", None)
        scanner_src = getattr(scanner, "source", None) if scanner is not None else None
        if isinstance(scanner_src, str) and scanner_src:
            canonical = scanner_src
            aliases.add(scanner_src)

        ble_dev = getattr(scanner_dev, "ble_device", scanner_dev)
        details = getattr(ble_dev, "details", None)
        if isinstance(details, dict):
            for key in ("source", "path"):
                val = details.get(key)
                if isinstance(val, str) and val:
                    aliases.add(val)
                    if canonical is None:
                        canonical = val
        elif details is not None:
            src_attr = getattr(details, "source", None)
            if isinstance(src_attr, str) and src_attr:
                aliases.add(src_attr)
                if canonical is None:
                    canonical = src_attr

        if canonical is None:
            canonical = str(type(details))
            aliases.add(canonical)

        return canonical, aliases

    def _select_ble_device(self, log_adapter=None):
        """Find the best BLEDevice for this thermostat, honoring adapter_source and bond history."""
        from homeassistant.components.bluetooth import async_scanner_devices_by_address

        now = time.monotonic()
        for src in [s for s, exp in self._failed_adapters.items() if exp <= now]:
            self._failed_adapters.pop(src, None)

        devices_iter = async_scanner_devices_by_address(self.hass, self.mac_address, connectable=True)
        devices_list = list(devices_iter) if devices_iter else []

        device = None
        selected_src: str | None = None
        configured_src = getattr(self, "adapter_source", "auto")
        fallback_active = getattr(self, "_fallback_active_until", 0) > now

        if devices_list:
            if log_adapter:
                log_adapter("Found %d adapters for %s:", len(devices_list), self.mac_address)
                for d in devices_list:
                    rssi = getattr(d.advertisement, "rssi", "unknown") if hasattr(d, "advertisement") else "unknown"
                    src, _ = self._extract_adapter_sources(d)
                    failed_note = " [deprioritized after failed connect/auth]" if src in self._failed_adapters else ""
                    log_adapter(" - Available Adapter: %s (RSSI: %s)%s", src, rssi, failed_note)

            def _sort_key(d) -> tuple[int, int]:
                src, _ = self._extract_adapter_sources(d)
                healthy = 0 if src in self._failed_adapters else 1
                rssi = (
                    getattr(d.advertisement, "rssi", -100)
                    if hasattr(d, "advertisement") and isinstance(getattr(d.advertisement, "rssi", None), (int, float))
                    else -100
                )
                return (healthy, int(rssi))

            devices_list.sort(key=_sort_key, reverse=True)

            strict_pin = False
            if configured_src != "auto":
                if fallback_active:
                    if log_adapter:
                        _LOGGER.warning(
                            "Preferred adapter %s is in fallback mode. Auto-selecting best bonded/RSSI adapter.",
                            configured_src,
                        )
                else:
                    strict_pin = True
                    for d in devices_list:
                        src, aliases = self._extract_adapter_sources(d)
                        if configured_src in aliases:
                            device = d.ble_device
                            selected_src = src
                            if log_adapter:
                                log_adapter(
                                    "Forced Bluetooth adapter %s for %s based on user config",
                                    src,
                                    self.mac_address,
                                )
                            break

            # Prefer the adapter that previously authenticated (holds the BLE SMP bond)
            if not device and not strict_pin and self._last_good_adapter_source:
                for d in devices_list:
                    src, aliases = self._extract_adapter_sources(d)
                    if self._last_good_adapter_source in aliases and src not in self._failed_adapters:
                        device = d.ble_device
                        selected_src = src
                        if log_adapter:
                            log_adapter(
                                "Selected previously bonded adapter %s for %s",
                                src,
                                self.mac_address,
                            )
                        break

            if not device and not strict_pin:
                cand_src, cand_aliases = self._extract_adapter_sources(devices_list[0])
                # In multi-scanner setups, do not grab ACL with an unbonded/failed non-preferred
                # adapter: holding ACL stops the thermostat from advertising to the bonded proxy.
                has_other_scanners = False
                async_current_scanners = getattr(bluetooth, "async_current_scanners", None)
                if callable(async_current_scanners):
                    try:
                        scanners = [
                            s for s in (async_current_scanners(self.hass) or [])
                            if getattr(s, "connectable", True)
                        ]
                        has_other_scanners = len(scanners) > 1
                    except Exception:
                        has_other_scanners = False

                is_preferred_or_bonded = (
                    (configured_src != "auto" and configured_src in cand_aliases)
                    or (self._last_good_adapter_source and self._last_good_adapter_source in cand_aliases)
                )
                if cand_src in self._failed_adapters and has_other_scanners and not is_preferred_or_bonded:
                    if log_adapter:
                        log_adapter(
                            "Skipping failed/unbonded adapter %s for %s while waiting for bonded proxy advertisement",
                            cand_src,
                            self.mac_address,
                        )
                else:
                    device = devices_list[0].ble_device
                    selected_src = cand_src
                    if log_adapter:
                        best_rssi = (
                            getattr(devices_list[0].advertisement, "rssi", "unknown")
                            if hasattr(devices_list[0], "advertisement")
                            else "unknown"
                        )
                        log_adapter(
                            "Selected best available adapter %s for %s (RSSI: %s dBm)",
                            selected_src,
                            self.mac_address,
                            best_rssi,
                        )

        if not device and (configured_src == "auto" or fallback_active) and not self._failed_adapters:
            device = (
                bluetooth.async_ble_device_from_address(self.hass, self.mac_address, connectable=True)
                or bluetooth.async_ble_device_from_address(self.hass, self.mac_address)
            )
            if device:
                selected_src, _ = self._extract_adapter_sources(device)
                if log_adapter:
                    log_adapter(
                        "Fallback selected Bluetooth adapter for %s is: %s",
                        self.mac_address,
                        selected_src,
                    )

        self._last_selected_adapter_source = selected_src
        return device

    async def connect(self) -> None:
        """Establish encrypted, Factory-Reset-ID-authenticated BLE connection."""
        if not await self._connect_lock.acquire():
            raise BleakError("Already connecting")

        try:
            if self.client and self.client.is_connected and self._authenticated:
                return

            if self.is_ota_mode:
                raise BleakError(f"Thermostat {self.mac_address} is in firmware update (OTA) mode")

            if self.client is not None:
                self._stale_client, self.client = self.client, None

            await self._disconnect_stale_client()

            _LOGGER.debug("Finding device %s", self.mac_address)
            log_adapter = _LOGGER.info if not self._has_connected_once else _LOGGER.debug
            device = self._select_ble_device(log_adapter=log_adapter)

            if not device:
                nf_count = int(self._adapter_cache.get("not_found_count", 0)) + 1
                if self._adapter_cache:
                    self._adapter_cache["not_found_count"] = nf_count
                if getattr(self, "adapter_source", "auto") != "auto" and nf_count >= 5:
                    self._fallback_active_until = time.monotonic() + 600
                    _LOGGER.warning(
                        "Device %s not found on preferred adapter %s after %d attempts. Enabled fallback for 10 min.",
                        self.mac_address,
                        self.adapter_source,
                        nf_count,
                    )
                raise BleakError(f"Device {self.mac_address} not found on eligible Bluetooth adapter")

            self._authenticated = False

            configured_src = getattr(self, "adapter_source", "auto")
            fallback_active = getattr(self, "_fallback_active_until", 0) > time.monotonic()
            preferred_sources: set[str] = set()
            if configured_src != "auto" and not fallback_active:
                preferred_sources.add(configured_src)
            elif self._last_good_adapter_source:
                preferred_sources.add(self._last_good_adapter_source)
            excluded_sources = set(self._failed_adapters.keys()) - preferred_sources
            client_cls = _build_client_class(preferred_sources, excluded_sources)

            _LOGGER.debug("Device [%s]: establishing connection", self.mac_address)
            self.client = await establish_connection(
                client_cls,
                device,
                self.mac_address,
                disconnected_callback=self._on_disconnected,
                ble_device_callback=self._select_ble_device,
            )
            connected_scanner = getattr(self.client, "_connected_scanner", None)
            actual_src = getattr(connected_scanner, "source", None) if connected_scanner is not None else None
            if isinstance(actual_src, str) and actual_src:
                self._last_selected_adapter_source = actual_src
            _LOGGER.debug(
                "Device [%s]: connection established via %s",
                self.mac_address,
                self._last_selected_adapter_source or "default",
            )

            self._record_discovered_services()

            _LOGGER.debug("Pairing with device %s", self.mac_address)
            await self.client.pair()
            _LOGGER.debug("Paired device %s", self.mac_address)

            stored_id = await self.read_device_info()
            had_stored_id = stored_id is not None

            if stored_id is None:
                _LOGGER.info("No stored Factory Reset ID for %s, reading in pairing mode", self.mac_address)
                device_id = await self.read_factory_reset_id()
                if not device_id:
                    raise EnstoPairingRequiredError(
                        f"Thermostat {self.mac_address} is not in pairing mode (Factory Reset ID read as 0). "
                        "Press the thermostat button for 0.5-7 s until the blue LED blinks."
                    )
                await self.write_device_info(self.mac_address, device_id)
                stored_id = device_id

            try:
                await self.write_factory_reset_id(stored_id)
            except Exception as auth_err:
                # Section 5.3: If the link is still connected when the write fails, the stored
                # Factory Reset ID was rejected (e.g. after a >7 s factory reset). Do NOT retry
                # automatically, or 5 failures will lock out authentication for 1 minute.
                if had_stored_id and self.client is not None and getattr(self.client, "is_connected", False):
                    self._stale_client, self.client = self.client, None
                    await self._disconnect_stale_client()
                    raise ConfigEntryAuthFailed(
                        f"Authentication rejected by {self.mac_address}. Put the thermostat in pairing mode to re-authenticate."
                    ) from auth_err
                raise

            self._authenticated = True

            model_number = await self.read_model_number()
            if model_number is None:
                raise BleakError("Could not read model number")
            self.model_number = model_number
            self.device_name = await self.read_device_name()

            _LOGGER.info(
                "Authenticated session with %s (%s)",
                self.device_name or self.model_number,
                self.mac_address,
            )
            self.connected_at = time.monotonic()
            self._has_connected_once = True
            self._failed_connect_count = 0
            self._reconnect_backoff_until = 0.0
            if self._adapter_cache:
                self._adapter_cache["not_found_count"] = 0
            if self._last_selected_adapter_source:
                self._last_good_adapter_source = self._last_selected_adapter_source
                if self._adapter_cache:
                    self._adapter_cache["last_good"] = self._last_selected_adapter_source
                self._failed_adapters.pop(self._last_selected_adapter_source, None)

        except ConfigEntryAuthFailed:
            # Never loop/backoff on auth rejection; HA pauses the entry for user reauth.
            if self.client is not None:
                self._stale_client = self.client
            self.client = None
            raise
        except Exception as err:
            if self._last_selected_adapter_source:
                if self._adapter_cache:
                    self._adapter_cache["not_found_count"] = 0
                err_text = str(err).lower()
                is_bond_mismatch = "authenticationfailed" in err_text or "pairing failed" in err_text
                if is_bond_mismatch and self._last_selected_adapter_source != getattr(self, "adapter_source", "auto"):
                    self._failed_adapters[self._last_selected_adapter_source] = time.monotonic() + 600.0
                elif getattr(self, "adapter_source", "auto") == "auto":
                    self._failed_adapters[self._last_selected_adapter_source] = time.monotonic() + 20.0
            self._failed_connect_count += 1
            base_backoff = min(120.0, 5.0 * (2 ** min(self._failed_connect_count - 1, 5)))
            jitter = random.uniform(0, 5.0)
            self._reconnect_backoff_until = time.monotonic() + base_backoff + jitter
            _LOGGER.error(
                "Failed to connect to %s: %s (attempt %d, backing off for %.1fs)",
                self.mac_address,
                err,
                self._failed_connect_count,
                base_backoff + jitter,
            )
            if self.client is not None:
                self._stale_client = self.client
            self.client = None
            raise
        finally:
            self._connect_lock.release()

    def _on_disconnected(self, client: BleakClient) -> None:
        """Handle disconnection event from bleak/proxy."""
        _LOGGER.debug("Device %s disconnected", self.mac_address)
        self._authenticated = False
        self._drop_client(client)
        if self.hass is not None:
            async_dispatcher_send(self.hass, f"ensto_connection_state_{self.mac_address}")

    async def ensure_connection(self, force: bool = False) -> None:
        """Ensure that we have an active, authenticated connection to the device."""
        if self.client and self.client.is_connected and self._authenticated:
            return

        now = time.monotonic()
        if not force and now < self._reconnect_backoff_until:
            wait_sec = self._reconnect_backoff_until - now
            raise BleakError(
                f"Connection backoff active for {self.mac_address} "
                f"({wait_sec:.1f}s remaining, {self._failed_connect_count} consecutive failures)"
            )

        await self.connect()

    async def _ble_read(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Read a direct GATT characteristic under the GATT lock."""
        async with self._gatt_lock:
            return await self._ble_read_unlocked(uuid, label)

    async def _ble_read_unlocked(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Internal unlocked implementation of single GATT read."""
        name = label or uuid
        client = self.client

        if not client or not client.is_connected or not self._authenticated:
            _LOGGER.error("Device not connected, cannot read %s.", name)
            return None

        try:
            data = await client.read_gatt_char(uuid)
            self._last_successful_read = time.monotonic()
            return bytes(data) if data is not None else None
        except BleakError as err:
            _LOGGER.error("BLE error reading %s: %s", name, err)
            self._drop_client(client)
            return None
        except Exception as err:
            _LOGGER.error("Failed to read %s: %s", name, err)
            self._drop_client(client)
            return None

    async def _ble_write(self, uuid: str, data: bytes | bytearray, label: str = "") -> bool:
        """Write a direct GATT characteristic with response=True under the GATT lock."""
        async with self._gatt_lock:
            return await self._ble_write_unlocked(uuid, data, label)

    async def _ble_write_unlocked(self, uuid: str, data: bytes | bytearray, label: str = "") -> bool:
        """Internal unlocked implementation of single GATT write."""
        name = label or uuid
        client = self.client

        if not client or not client.is_connected or not self._authenticated:
            _LOGGER.error("Device not connected, cannot write %s.", name)
            return False

        try:
            await client.write_gatt_char(uuid, bytes(data), response=True)
            self._last_successful_read = time.monotonic()
            return True
        except BleakError as err:
            _LOGGER.error("BLE error writing %s: %s", name, err)
            self._drop_client(client)
            return False
        except Exception as err:
            _LOGGER.error("Failed to write %s: %s", name, err)
            self._drop_client(client)
            return False

    def _drop_client(self, client: BleakClient) -> None:
        """Forget a failed connection unless a newer one has already replaced it."""
        if self.client is client:
            self.client = None
            self._stale_client = client

    async def _disconnect_stale_client(self) -> None:
        """Close a failed connection so the adapter or proxy releases it."""
        client, self._stale_client = self._stale_client, None
        if client is None:
            return
        _LOGGER.debug("Closing old connection to %s", self.mac_address)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=10)
        except Exception as err:
            _LOGGER.debug("Error closing old connection to %s: %s", self.mac_address, err)

    async def _ble_read_split(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Read a segmented characteristic with CRC-6 verification under the GATT lock."""
        async with self._gatt_lock:
            return await self._ble_read_split_unlocked(uuid, label)

    async def _ble_read_split_unlocked(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Read all segments of a characteristic and verify START/END framing and CRC-6.

        Retries once automatically if segment framing or CRC-6 fails (Appendix B).
        Preserves all trailing 0x00 bytes of the binary payload.
        """
        name = label or uuid
        for attempt in range(2):
            segments: list[bytes] = []
            try:
                async with asyncio.timeout(SPLIT_OPERATION_TIMEOUT):
                    for _ in range(MAX_SPLIT_PACKETS):
                        packet = await self._ble_read_unlocked(uuid, label)
                        if packet is None:
                            return None
                        if not packet:
                            raise SegmentError("Received empty ATT packet")

                        segments.append(bytes(packet))
                        if packet[0] & 0x40:
                            break
                    else:
                        raise SegmentError(f"Exceeded {MAX_SPLIT_PACKETS} segments reading {name}")

                return reassemble_segments(segments)
            except (SegmentError, TimeoutError) as err:
                if attempt == 0 and self.client and self.client.is_connected:
                    _LOGGER.warning("Segmented read error on %s (%s), retrying once", name, err)
                    continue
                _LOGGER.error("Segmented read failed on %s: %s", name, err)
                return None

        return None

    async def _ble_write_split(self, uuid: str, data: bytes, label: str = "") -> bool:
        """Write a segmented characteristic with MTU-4 chunking and CRC-6 under the GATT lock."""
        async with self._gatt_lock:
            return await self._ble_write_split_unlocked(uuid, data, label)

    async def _ble_write_split_unlocked(self, uuid: str, data: bytes, label: str = "") -> bool:
        """Split payload by negotiated MTU - 4, attach START/END+CRC6 headers, and write sequentially."""
        raw_mtu = getattr(self.client, "mtu_size", 23) if self.client else 23
        mtu = raw_mtu if isinstance(raw_mtu, int) and raw_mtu >= 23 else 23
        segments = segment_payload(data, mtu=mtu)

        for index, packet in enumerate(segments, start=1):
            _LOGGER.debug(
                "Writing %s segment %d/%d (%d bytes, MTU=%d)",
                label or uuid,
                index,
                len(segments),
                len(packet),
                mtu,
            )
            if not await self._ble_write_unlocked(uuid, packet, label):
                return False
            if index < len(segments):
                await asyncio.sleep(0.05)

        return True

    async def write_device_info(self, device_address: str, factory_reset_id: int) -> None:
        """Persist Factory Reset ID to Home Assistant storage."""
        await self.storage_manager.async_save_device_data(device_address, factory_reset_id)

    async def read_device_info(self) -> Optional[int]:
        """Load stored Factory Reset ID from Home Assistant storage."""
        device_data = await self.storage_manager.async_load_device_data(self.mac_address)
        if device_data:
            return device_data.get("factory_reset_id")
        return None

    def find_ensto_devices(self) -> dict[str, tuple[Any, Any, ParsedAdvertisement]]:
        """Scan and find all Ensto thermostats supporting current or legacy advertisements."""
        discovered: dict[str, tuple[Any, Any, ParsedAdvertisement]] = {}

        for discovery_info in bluetooth.async_discovered_service_info(self.hass):
            adv = getattr(discovery_info, "advertisement", discovery_info)
            mdata = getattr(adv, "manufacturer_data", None) or getattr(
                discovery_info, "manufacturer_data", None
            )
            if not mdata or not any(cid in mdata for cid in ALL_MANUFACTURER_IDS):
                continue
            name = getattr(discovery_info, "name", None) or getattr(adv, "local_name", None)
            parsed = parse_advertisement(mdata, name)
            if parsed is not None and not parsed.is_ota:
                discovered[discovery_info.address] = (discovery_info, adv, parsed)

        return discovered

    def find_devices_in_pairing_mode(self) -> dict[str, tuple[Any, Any]]:
        """Find Ensto BLE thermostats currently advertising pairing state 1."""
        pairing_devices: dict[str, tuple[Any, Any]] = {}
        for addr, (discovery_info, adv, parsed) in self.find_ensto_devices().items():
            latest = bluetooth.async_last_service_info(self.hass, addr)
            if latest is not None:
                latest_parsed = parse_advertisement(
                    getattr(latest, "manufacturer_data", None),
                    getattr(latest, "name", None),
                )
                if latest_parsed is not None:
                    parsed = latest_parsed
            if parsed.is_pairing:
                _LOGGER.info(
                    "Ensto thermostat %s (%s, model %s) is in pairing mode",
                    discovery_info.name,
                    addr,
                    parsed.model_raw,
                )
                pairing_devices[addr] = (discovery_info, adv)
        return pairing_devices

    async def read_factory_reset_id(self) -> Optional[int]:
        """Read 10-byte Device Factory Reset ID characteristic (never logs the credential)."""
        data = await self.client.read_gatt_char(FACTORY_RESET_ID_UUID)
        reset_id, _mac = decode_factory_reset_id(bytes(data))
        return reset_id

    async def write_factory_reset_id(self, factory_reset_id: int) -> None:
        """Write 4-byte Factory Reset ID to authenticate the BLE session."""
        id_bytes = int(factory_reset_id).to_bytes(4, byteorder="little")
        await self.client.write_gatt_char(FACTORY_RESET_ID_UUID, id_bytes, response=True)

    async def async_refresh_config_cache(self) -> None:
        """Refresh all slow-changing configuration settings from the device."""
        if not self._authenticated or not self.client or not self.client.is_connected:
            return

        profile = self.model_profile

        async def _safe_read(label: str, coro):
            if not self.client or not self.client.is_connected:
                return None
            try:
                return await coro
            except Exception as err:
                _LOGGER.warning("Error reading %s for %s: %s", label, self.mac_address, err)
                return None

        boost = await _safe_read("boost", self.read_boost())
        if boost:
            self.config_data["boost"] = boost

        h_mode = await _safe_read("heating mode", self.read_heating_mode())
        if h_mode is not None:
            self.config_data["heating_mode"] = h_mode

        p_cycle = await _safe_read("power control cycle", self.read_power_control_cycle())
        if p_cycle is not None:
            self.config_data["power_control_cycle"] = p_cycle

        adaptive = await _safe_read("adaptive temp", self.read_adaptive_temp_control())
        if adaptive is not None:
            self.config_data["adaptive_temp"] = adaptive["enabled"]

        dst = await _safe_read("daylight saving", self.read_daylight_saving())
        if dst:
            self.config_data["daylight_saving"] = dst

        # Calibration characteristic also carries 18-byte Setpoint Limits on all models (Section 6.5)
        calib = await _safe_read("room calibration and setpoint limits", self.read_room_sensor_calibration())
        if calib is not None:
            self.config_data["calibration_and_limits"] = calib
            if profile.has_room_sensor:
                self.config_data["calibration"] = calib["calibration_value"]

        h_power = await _safe_read("heating power", self.read_heating_power())
        if h_power:
            self.config_data["heating_power"] = h_power

        fa = await _safe_read("floor area", self.read_floor_area())
        if fa:
            self.config_data["floor_area"] = fa

        e_unit = await _safe_read("energy unit", self.read_energy_unit())
        if e_unit:
            self.config_data["energy_unit"] = e_unit

        vac = await _safe_read("vacation time", self.read_vacation_time())
        if vac:
            self.config_data["vacation_time"] = vac

        cal_mode = await _safe_read("calendar mode", self.read_calendar_mode())
        if cal_mode is not None:
            self.config_data["calendar_mode"] = cal_mode

        led = await _safe_read("LED brightness", self.read_led_brightness())
        if led:
            self.config_data["led_brightness"] = led

        lock = await _safe_read("child lock", self.read_child_lock())
        if lock:
            self.config_data["child_lock"] = lock

        if profile.has_floor_limits:
            fl = await _safe_read("floor limits", self.read_floor_limits())
            if fl:
                self.config_data["floor_limits"] = fl

        if profile.has_floor_sensor:
            fs = await _safe_read("floor sensor config", self.read_floor_sensor_config())
            if fs:
                self.config_data["floor_sensor_type"] = fs

        if self.supports_primary_secondary():
            pc = await _safe_read("primary control data", self.read_primary_control_data())
            if pc:
                self.config_data["primary_control"] = pc

        if self.supports_external_control():
            ec = await _safe_read("external control", self.read_external_control())
            if ec:
                self.config_data["external_control"] = ec
                self.config_data["force_control"] = ec

        async_dispatcher_send(self.hass, f"ensto_config_updated_{self.mac_address}")
        _LOGGER.debug("Configuration cache refreshed for %s", self.mac_address)

    def parse_real_time_indication(self, data: bytes) -> dict[str, Any]:
        """Parse 19-, 21-, or 37-byte Real-Time Indication payload."""
        parsed = decode_real_time_indication(data)
        if not parsed:
            _LOGGER.error("Invalid real-time indication length: %s", len(data) if data else 0)
        return parsed

    async def read_model_number(self) -> Optional[str]:
        """Read Model Number via Device Information Service."""
        raw = await self._ble_read(MODEL_NUMBER_UUID, "model number")
        if raw is None:
            return None
        return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip() or None

    async def read_device_name(self) -> Optional[str]:
        """Read user-defined 60-byte segmented Device Name."""
        raw = await self._ble_read_split(DEVICE_NAME_UUID, "device name")
        if raw is None:
            return None
        name_bytes = raw.split(b"\x00", 1)[0]
        if not name_bytes:
            return None
        try:
            return name_bytes.decode("utf-8")
        except UnicodeDecodeError as err:
            _LOGGER.error("Failed to decode device name: %s", err)
            return None

    async def read_software_revision(self) -> Optional[str]:
        """Read Software Revision ('<app>;<ble_stack>;<bootloader>')."""
        data = await self._ble_read(SOFTWARE_REVISION_UUID, "software revision")
        if data is None:
            return None
        self.sw_version_info = decode_software_revision(data)
        return self.sw_version_info["raw"]

    async def read_hardware_revision(self) -> Optional[str]:
        """Read 4-byte Hardware Revision ('major.minor' or None when 0.0)."""
        data = await self._ble_read(HARDWARE_REVISION_UUID, "hardware revision")
        if data is None:
            return None
        return decode_hardware_revision(data)

    async def read_manufacturing_date(self) -> Optional[str]:
        """Read 4-byte Manufacturing Date ('YYYY-MM-DD')."""
        data = await self._ble_read(MANUFACTURING_DATE_UUID, "manufacturing date")
        if data is None:
            return None
        self.manufacturing_date = decode_manufacturing_date(data)
        return self.manufacturing_date

    async def read_boost(self) -> Optional[dict[str, Any]]:
        """Read 8-byte Boost configuration."""
        data = await self._ble_read(BOOST_UUID, "boost config")
        if not data or len(data) < 8:
            return None
        offset_raw = int.from_bytes(data[1:3], byteorder="little", signed=True)
        return {
            "enabled": bool(data[0]),
            "offset_degrees": offset_raw / 100.0,
            "offset_percentage": int.from_bytes([data[3]], byteorder="little", signed=True),
            "setpoint_minutes": int.from_bytes(data[4:6], byteorder="little"),
            "remaining_minutes": int.from_bytes(data[6:8], byteorder="little"),
        }

    async def write_boost(
        self,
        enabled: bool,
        offset_degrees: float,
        offset_percentage: int,
        duration_minutes: int,
    ) -> bool:
        """Write 8-byte Boost configuration (remaining bytes written as 0 per Section 9.5)."""
        if not (-20 <= offset_degrees <= 20):
            _LOGGER.error("Boost temperature offset out of range (-20..20): %s", offset_degrees)
            return False
        if not (-100 <= offset_percentage <= 100):
            _LOGGER.error("Boost percentage offset out of range (-100..100): %s", offset_percentage)
            return False
        if not (0 <= duration_minutes <= 65535):
            _LOGGER.error("Boost duration out of range (0..65535): %s", duration_minutes)
            return False

        data = bytearray(8)
        data[0] = 1 if enabled else 0
        data[1:3] = int(round(offset_degrees * 100)).to_bytes(2, byteorder="little", signed=True)
        data[3:4] = int(offset_percentage).to_bytes(1, byteorder="little", signed=True)
        data[4:6] = int(duration_minutes).to_bytes(2, byteorder="little")
        data[6:8] = b"\x00\x00"
        return await self._ble_write(BOOST_UUID, data, "boost config")

    async def read_heating_mode(self) -> Optional[dict[str, Any]]:
        """Read 1-byte Heating Mode."""
        data = await self._ble_read(HEATING_MODE_UUID, "heating mode")
        if not data:
            return None
        mode_number = data[0]
        return {
            "mode_number": mode_number,
            "mode_name": MODE_MAP.get(mode_number, "Unknown"),
        }

    async def write_heating_mode(self, mode: int) -> bool:
        """Write 1-byte Heating Mode and confirm acceptance by reading back (Section 9.4)."""
        if mode not in MODE_MAP:
            _LOGGER.error("Invalid heating mode %s (valid: 1..4)", mode)
            return False
        if not await self._ble_write(HEATING_MODE_UUID, bytes([mode]), "heating mode"):
            return False
        verify = await self._ble_read(HEATING_MODE_UUID, "heating mode confirm")
        if verify and len(verify) == 1 and verify[0] in MODE_MAP and verify[0] != mode:
            _LOGGER.warning(
                "Thermostat %s rejected heating mode %s (remained in %s)",
                self.mac_address,
                MODE_MAP.get(mode),
                MODE_MAP.get(verify[0]),
            )
            return False
        return True

    async def set_heating_mode(self, mode: int) -> None:
        """Set heating mode."""
        await self.write_heating_mode(mode)

    async def read_power_control_cycle(self) -> Optional[int]:
        """Read 1-byte Power Control Cycle in minutes (30-180, Section 9.4)."""
        data = await self._ble_read(POWER_CONTROL_CYCLE_UUID, "power control cycle")
        if not data:
            return None
        return int(data[0])

    async def write_power_control_cycle(self, minutes: int) -> bool:
        """Write 1-byte Power Control Cycle in minutes (30-180, Section 9.4)."""
        if not (30 <= minutes <= 180):
            _LOGGER.error("Power control cycle must be between 30 and 180 minutes: %s", minutes)
            return False
        return await self._ble_write(
            POWER_CONTROL_CYCLE_UUID, bytes([int(minutes)]), "power control cycle"
        )

    async def read_adaptive_temp_control(self) -> Optional[dict[str, bool]]:
        """Read Adaptive Temperature Control setting."""
        data = await self._ble_read(ADAPTIVE_TEMPERATURE_CONTROL_UUID, "adaptive temperature control")
        if not data:
            return None
        return {"enabled": bool(data[0])}

    async def write_adaptive_temp_control(self, enabled: bool) -> bool:
        """Write Adaptive Temperature Control setting."""
        return await self._ble_write(
            ADAPTIVE_TEMPERATURE_CONTROL_UUID,
            bytes([1 if enabled else 0]),
            "adaptive temperature control",
        )

    async def set_adaptive_temp_control(self, enabled: bool) -> None:
        """Set adaptive temperature control."""
        await self.write_adaptive_temp_control(enabled)

    async def read_date_and_time(self) -> Optional[dict[str, int]]:
        """Read 7-byte UTC Date and Time."""
        data = await self._ble_read(DATE_AND_TIME_UUID, "date and time")
        if data is None or len(data) != 7:
            return None
        return {
            "year": int.from_bytes(data[0:2], byteorder="little"),
            "month": data[2],
            "day": data[3],
            "hour": data[4],
            "minute": data[5],
            "second": data[6],
        }

    async def write_date_and_time(
        self,
        year: int,
        month: int,
        day: int,
        hour: int,
        minute: int,
        second: int,
    ) -> bool:
        """Write 7-byte UTC Date and Time."""
        if not (0 <= year <= 9999 and 1 <= month <= 12 and 1 <= day <= 31):
            return False
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return False
        year_bytes = year.to_bytes(2, byteorder="little")
        data = bytearray([year_bytes[0], year_bytes[1], month, day, hour, minute, second])
        return await self._ble_write(DATE_AND_TIME_UUID, data, "UTC time")

    async def sync_date_and_time(self, drift_seconds: float = 0.0, force: bool = False) -> bool:
        """Set device clock to Home Assistant UTC time."""
        failed_at = self._clock_sync_failed_at
        if not force and failed_at is not None and time.monotonic() - failed_at < CLOCK_SYNC_RETRY_DELAY:
            return False

        device_name = self.device_name or "Unknown Device"
        now = dt_util.utcnow()
        success = await self.write_date_and_time(
            now.year, now.month, now.day, now.hour, now.minute, now.second
        )

        if success:
            if failed_at is not None:
                _LOGGER.info("Clock synchronization on %s (%s) recovered", device_name, self.mac_address)
                self._clock_sync_failed_at = None
            days, rem = divmod(int(drift_seconds) // 60, 24 * 60)
            hours, minutes = divmod(rem, 60)
            if days:
                drift = f"{days} d {hours} h {minutes} min"
            elif hours:
                drift = f"{hours} h {minutes} min"
            else:
                drift = f"{minutes} min"
            _LOGGER.debug("Clock on %s (%s) drifted %s, synchronized", device_name, self.mac_address, drift)
            return True

        if failed_at is None:
            _LOGGER.warning(
                "Failed to synchronize clock on %s (%s), retrying in %d min",
                device_name,
                self.mac_address,
                CLOCK_SYNC_RETRY_DELAY // 60,
            )
        self._clock_sync_failed_at = time.monotonic()
        return False

    async def read_daylight_saving(self) -> Optional[dict[str, Any]]:
        """Read 8-byte Daylight Saving Configuration (Section 9.3)."""
        data = await self._ble_read(DAYLIGHT_SAVING_UUID, "daylight saving config")
        if not data or len(data) < 8:
            return None
        return {
            "enabled": bool(data[0]),
            "winter_to_summer_offset": int.from_bytes(data[2:4], byteorder="little", signed=True),
            "summer_to_winter_offset": int.from_bytes(data[4:6], byteorder="little", signed=True),
            "timezone_offset": int.from_bytes(data[6:8], byteorder="little", signed=True),
        }

    async def write_daylight_saving(
        self,
        enabled: bool,
        winter_to_summer: int = 0,
        summer_to_winter: int = 0,
        timezone_offset: int = 0,
    ) -> bool:
        """Write 8-byte Daylight Saving Configuration (bytes 1..5 reserved = 0, Section 9.3)."""
        data = bytearray(8)
        data[0] = 1 if enabled else 0
        data[1] = 0
        data[2:4] = int(winter_to_summer).to_bytes(2, byteorder="little", signed=True)
        data[4:6] = int(summer_to_winter).to_bytes(2, byteorder="little", signed=True)
        data[6:8] = int(timezone_offset).to_bytes(2, byteorder="little", signed=True)
        return await self._ble_write(DAYLIGHT_SAVING_UUID, data, "daylight saving config")

    async def read_floor_limits(self) -> Optional[dict[str, float]]:
        """Read 4-byte Floor Limits (Combination mode, ECO16BT, ÷100 °C)."""
        data = await self._ble_read(FLOOR_LIMITS_UUID, "floor limits")
        if not data or len(data) != 4:
            return None
        return {
            "low_value": int.from_bytes(data[0:2], byteorder="little") / 100.0,
            "high_value": int.from_bytes(data[2:4], byteorder="little") / 100.0,
        }

    async def write_floor_limits(self, low_value: float, high_value: float) -> bool:
        """Write 4-byte Floor Limits (high must be at least 8 °C above low, Section 9.4)."""
        if not (5 <= low_value <= 42) or not (13 <= high_value <= 50) or (high_value - low_value < 8):
            _LOGGER.error("Invalid floor limits: min=%.1f, max=%.1f (must be >=8 °C apart)", low_value, high_value)
            return False
        data = bytearray(4)
        data[0:2] = int(round(low_value * 100)).to_bytes(2, byteorder="little")
        data[2:4] = int(round(high_value * 100)).to_bytes(2, byteorder="little")
        return await self._ble_write(FLOOR_LIMITS_UUID, data, "floor limits")

    async def read_floor_sensor_config(self) -> Optional[dict[str, Any]]:
        """Read all 13 bytes of Floor Sensor Type characteristic (Section 9.4)."""
        data = await self._ble_read(FLOOR_SENSOR_TYPE_UUID, "floor sensor config")
        return decode_floor_sensor_config(data) if data else None

    async def write_floor_sensor_config(self, params: dict[str, Any]) -> bool:
        """Write 13-byte Floor Sensor Type preset."""
        data = bytearray(13)
        data[0] = params["sensor_type"]
        data[1:3] = params["sensor_missing_limit"].to_bytes(2, byteorder="little")
        data[3:5] = params["sensor_b_value"].to_bytes(2, byteorder="little")
        data[5:7] = params["pull_up_resistor"].to_bytes(2, byteorder="little")
        data[7:9] = params["sensor_broken_limit"].to_bytes(2, byteorder="little")
        data[9:11] = params["resistance_25c"].to_bytes(2, byteorder="little")
        # Preset table stores raw tenths (-1 = -0.1 °C)
        raw_offset = int(params["offset"])
        data[11:13] = raw_offset.to_bytes(2, byteorder="little", signed=True)
        return await self._ble_write(FLOOR_SENSOR_TYPE_UUID, data, "floor sensor config")

    async def write_floor_sensor_offset(self, offset_c: float) -> bool:
        """Read-modify-write only the floor sensor calibration offset (bytes 11-12, Section 9.4)."""
        current = self.config_data.get("floor_sensor_type")
        raw_13b = current.get("raw_data") if isinstance(current, dict) else None
        if not raw_13b or len(raw_13b) < 13:
            fresh = await self.read_floor_sensor_config()
            if not fresh or not fresh.get("raw_data"):
                return False
            current = fresh
            raw_13b = fresh["raw_data"]

        payload = encode_floor_sensor_offset_update(raw_13b, offset_c)
        if not await self._ble_write(FLOOR_SENSOR_TYPE_UUID, payload, "floor sensor calibration"):
            return False

        updated = decode_floor_sensor_config(payload)
        if updated:
            self.config_data["floor_sensor_type"] = updated
        return True

    async def read_room_sensor_calibration(self) -> Optional[dict[str, Any]]:
        """Read 2-byte or 18-byte Room Temperature Calibration and Setpoint Limits (Section 9.4)."""
        data = await self._ble_read(
            CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID, "room calibration and setpoint limits"
        )
        return decode_room_calibration_and_limits(data) if data else None

    async def write_room_sensor_calibration(self, value: float) -> bool:
        """Write 2-byte room temperature calibration value (-5.0..+5.0 °C, Section 9.4)."""
        try:
            payload = encode_room_calibration_only(value)
        except ValueError as err:
            _LOGGER.error("%s", err)
            return False
        return await self._ble_write(
            CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID, payload, "room sensor calibration"
        )

    async def write_setpoint_limit(
        self,
        mode_key: str,
        *,
        min_val: float | None = None,
        max_val: float | None = None,
    ) -> bool:
        """Read-modify-write 18-byte per-mode Setpoint Limits (Section 9.4)."""
        cal = self.config_data.get("calibration_and_limits")
        raw_18b = cal.get("raw_data") if isinstance(cal, dict) else None
        if not raw_18b or len(raw_18b) < 18:
            fresh = await self.read_room_sensor_calibration()
            if not fresh or len(fresh.get("raw_data") or b"") < 18:
                _LOGGER.error("Setpoint limits not supported by firmware on %s", self.mac_address)
                return False
            raw_18b = fresh["raw_data"]

        payload = encode_room_calibration_and_limits(
            raw_18b,
            mode_key=mode_key,
            min_val=min_val,
            max_val=max_val,
            room_hard_max=self.model_profile.room_max_c,
        )
        if not await self._ble_write(
            CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID, payload, f"setpoint limits ({mode_key})"
        ):
            return False

        updated = decode_room_calibration_and_limits(payload)
        if updated:
            self.config_data["calibration_and_limits"] = updated
        return True

    async def read_heating_power(self) -> Optional[dict[str, int]]:
        """Read 2-byte nominal Heating Power in watts (Section 9.7)."""
        data = await self._ble_read(HEATING_POWER_UUID, "heating power")
        if not data or len(data) < 2:
            return None
        return {"heating_power": int.from_bytes(data[0:2], byteorder="little")}

    async def write_heating_power(self, value: int) -> bool:
        """Write 2-byte nominal Heating Power in watts (0-9999)."""
        if not (0 <= value <= 9999):
            return False
        return await self._ble_write(
            HEATING_POWER_UUID, int(value).to_bytes(2, byteorder="little"), "heating power"
        )

    async def read_floor_area(self) -> Optional[dict[str, float]]:
        """Read 2-byte Floor Area To Heat scaled by ÷10 m² (Section 9.7)."""
        data = await self._ble_read(FLOOR_AREA_UUID, "floor area")
        if not data or len(data) < 2:
            return None
        raw = int.from_bytes(data[0:2], byteorder="little")
        return {"floor_area": round(raw / 10.0, 1)}

    async def write_floor_area(self, value: float) -> bool:
        """Write 2-byte Floor Area To Heat scaled by ×10 (0.0-6553.5 m², Section 9.7)."""
        if not (0.0 <= value <= 6553.5):
            _LOGGER.error("Floor area must be between 0.0 and 6553.5 m²: %s", value)
            return False
        raw = int(round(value * 10))
        return await self._ble_write(
            FLOOR_AREA_UUID, raw.to_bytes(2, byteorder="little"), "floor area"
        )

    async def read_energy_unit(self) -> Optional[dict[str, Any]]:
        """Read 4-byte Energy Unit currency and price per kWh (Section 9.7)."""
        data = await self._ble_read(ENERGY_UNIT_UUID, "energy unit")
        if not data or len(data) < 4:
            return None
        currency = data[0]
        price_raw = int.from_bytes(data[2:4], byteorder="little")
        return {
            "currency_code": currency,
            "currency_name": CURRENCY_MAP.get(currency, "Unknown"),
            "currency_symbol": CURRENCY_SYMBOLS.get(currency, ""),
            "price": price_raw / 100.0,
        }

    async def write_energy_unit(self, currency: int, price: float) -> bool:
        """Write 4-byte Energy Unit currency and price per kWh (Section 9.7)."""
        if currency not in CURRENCY_MAP or not (0 <= price <= 655.35):
            return False
        data = bytearray(4)
        data[0] = int(currency)
        data[1] = 0
        data[2:4] = int(round(price * 100)).to_bytes(2, byteorder="little")
        return await self._ble_write(ENERGY_UNIT_UUID, data, "energy unit")

    async def read_led_brightness(self) -> Optional[dict[str, int]]:
        """Read 3-byte LED Brightness [red, green, blue] 0-100% (Section 9.7)."""
        data = await self._ble_read(LED_BRIGHTNESS_UUID, "LED brightness")
        return decode_led_brightness(data) if data else None

    async def write_led_brightness(self, red: int, green: int, blue: int) -> bool:
        """Write 3-byte LED Brightness [red, green, blue] 0-100% (Section 9.7)."""
        payload = encode_led_brightness(red, green, blue)
        return await self._ble_write(LED_BRIGHTNESS_UUID, payload, "LED brightness")

    async def read_child_lock(self) -> Optional[dict[str, Any]]:
        """Read 3-byte Child Lock [enabled, pin] (Section 9.7)."""
        data = await self._ble_read(CHILD_LOCK_UUID, "child lock")
        return decode_child_lock(data) if data else None

    async def write_child_lock(self, enabled: bool, pin: int | None = None) -> bool:
        """Write 3-byte Child Lock preserving existing PIN when pin is None (Section 9.7)."""
        if pin is None:
            cached = self.config_data.get("child_lock")
            if not cached:
                cached = await self.read_child_lock()
            pin = int(cached.get("pin", 0)) if cached else 0
        payload = encode_child_lock(enabled, pin)
        if not await self._ble_write(CHILD_LOCK_UUID, payload, "child lock"):
            return False
        self.config_data["child_lock"] = {"enabled": enabled, "pin": pin}
        return True

    async def read_power_consumption(self) -> Optional[dict[str, Any]]:
        """Read 54-byte Power Consumption history (last 25 hours, Section 9.6)."""
        data = await self._ble_read_split(
            REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID, "power consumption"
        )
        return decode_power_consumption(data) if data else None

    async def read_monitoring_data(self) -> Optional[dict[str, Any]]:
        """Read 891-byte Monitoring Data (8d, 13m, 168h temps, Section 9.6)."""
        data = await self._ble_read_split(MONITORING_DATA_UUID, "monitoring data")
        return decode_monitoring_data(data) if data else None

    async def read_vacation_time(self) -> Optional[dict[str, Any]]:
        """Read 15-byte Vacation Time configuration (Section 9.5)."""
        data = await self._ble_read(VACATION_TIME_UUID, "vacation time")
        if data is None or len(data) < 15:
            return None
        try:
            time_from_naive = datetime(2000 + data[0], data[1], data[2], data[3], data[4])
            time_from = dt_util.as_utc(dt_util.as_local(time_from_naive))
            time_to_naive = datetime(2000 + data[5], data[6], data[7], data[8], data[9])
            time_to = dt_util.as_utc(dt_util.as_local(time_to_naive))
        except ValueError as err:
            _LOGGER.error("Invalid vacation date on %s: %s", self.mac_address, err)
            return None

        offset_temp_raw = int.from_bytes(data[10:12], byteorder="little", signed=True)
        return {
            "time_from": time_from,
            "time_to": time_to,
            "offset_temperature": offset_temp_raw / 100.0,
            "offset_percentage": int.from_bytes([data[12]], byteorder="little", signed=True),
            "enabled": bool(data[13]),
            "active": bool(data[14]),
        }

    async def write_vacation_time(
        self,
        time_from: datetime,
        time_to: datetime,
        offset_temperature: float,
        offset_percentage: int,
        enabled: bool,
    ) -> bool:
        """Write 15-byte Vacation Time configuration (byte 14 active written as 0 per Section 9.5)."""
        if not (-20 <= offset_temperature <= 20) or not (-100 <= offset_percentage <= 100):
            return False

        local_from = dt_util.as_local(time_from)
        local_to = dt_util.as_local(time_to)
        from_year = local_from.year - 2000
        to_year = local_to.year - 2000
        if not (0 <= from_year <= 255 and 0 <= to_year <= 255):
            return False

        data = bytearray(15)
        data[0:5] = bytes([from_year, local_from.month, local_from.day, local_from.hour, local_from.minute])
        data[5:10] = bytes([to_year, local_to.month, local_to.day, local_to.hour, local_to.minute])
        data[10:12] = int(round(offset_temperature * 100)).to_bytes(2, byteorder="little", signed=True)
        data[12:13] = int(offset_percentage).to_bytes(1, byteorder="little", signed=True)
        data[13] = 1 if enabled else 0
        data[14] = 0
        return await self._ble_write(VACATION_TIME_UUID, data, "vacation time")

    async def read_calendar_mode(self) -> Optional[dict[str, bool]]:
        """Read 1-byte Calendar (Weekly Schedule) Mode."""
        data = await self._ble_read(CALENDAR_MODE_UUID, "calendar mode")
        if not data:
            return None
        return {"enabled": bool(data[0])}

    async def write_calendar_mode(self, enabled: bool) -> bool:
        """Write 1-byte Calendar (Weekly Schedule) Mode."""
        return await self._ble_write(
            CALENDAR_MODE_UUID, bytes([1 if enabled else 0]), "calendar mode"
        )

    async def read_schedule_name(self) -> Optional[str]:
        """Select record 8 and perform segmented read of 61-byte Schedule Name (Section 9.5)."""
        if not await self._ble_write(CALENDAR_CONTROL_UUID, bytes([8]), "calendar control (name)"):
            return None
        await asyncio.sleep(0.1)
        data = await self._ble_read_split(CALENDAR_DAY_UUID, "schedule name")
        return decode_schedule_name(data) if data else None

    async def read_calendar_day(self, day: int) -> Optional[dict[str, Any]]:
        """Select day 1..7 and read 49-byte Calendar Day record (Section 9.5)."""
        if not (1 <= day <= 7):
            return None
        if not await self._ble_write(CALENDAR_CONTROL_UUID, bytes([day]), "calendar control"):
            return None
        await asyncio.sleep(0.1)
        data = await self._ble_read_split(CALENDAR_DAY_UUID, f"calendar day {day}")
        parsed = decode_calendar_day_record(data) if data else None
        if parsed:
            parsed["day_name"] = DAY_NAMES.get(day, f"Day {day}")
        return parsed

    async def write_calendar_day(self, day: int, programs: list[dict[str, Any]]) -> bool:
        """Segmented write of 49-byte Calendar Day record followed by Calendar Control = 0 commit."""
        try:
            payload = encode_calendar_day_record(day, programs)
        except ValueError as err:
            _LOGGER.error("Invalid calendar day payload: %s", err)
            return False

        if not await self._ble_write_split(CALENDAR_DAY_UUID, payload, f"calendar day {day}"):
            return False
        await asyncio.sleep(0.1)
        return await self._ble_write(CALENDAR_CONTROL_UUID, bytes([0]), "calendar confirm")

    async def read_weekly_schedule(self) -> Optional[dict[str, Any]]:
        """Read schedule name (record 8) and all 7 days (records 1..7, Section 9.5)."""
        name = await self.read_schedule_name()
        days: dict[str, list[dict[str, Any]]] = {}
        for day_num in range(1, 8):
            day_rec = await self.read_calendar_day(day_num)
            if day_rec is None:
                return None
            days[DAY_NAMES[day_num].lower()] = day_rec["programs"]
        return {
            "name": name or "",
            "days": days,
        }

    async def write_weekly_schedule(
        self,
        *,
        name: str | None = None,
        days: dict[int, list[dict[str, Any]]] | None = None,
    ) -> bool:
        """Write schedule name and/or multiple days, then commit once to flash (Calendar Control = 0)."""
        wrote_any = False
        if name is not None:
            name_payload = encode_schedule_name(name)
            if not await self._ble_write_split(CALENDAR_DAY_UUID, name_payload, "schedule name"):
                return False
            wrote_any = True
            await asyncio.sleep(0.05)

        if days:
            for day_num, programs in sorted(days.items()):
                day_payload = encode_calendar_day_record(day_num, programs)
                if not await self._ble_write_split(
                    CALENDAR_DAY_UUID, day_payload, f"calendar day {day_num}"
                ):
                    return False
                wrote_any = True
                await asyncio.sleep(0.05)

        if not wrote_any:
            return True
        return await self._ble_write(CALENDAR_CONTROL_UUID, bytes([0]), "calendar confirm")

    async def read_external_control(self) -> Optional[dict[str, Any]]:
        """Read 19-byte External Control characteristic (Section 10.4)."""
        data = await self._ble_read(EXTERNAL_CONTROL_UUID, "external control")
        if not data or len(data) < 19:
            return None
        parsed = decode_external_control(data)
        if parsed:
            self.config_data["external_control"] = parsed
            self.config_data["force_control"] = parsed
        return parsed

    def _ensure_not_group_secondary(self) -> None:
        """Raise EnstoSecondaryWriteBlockedError if device is a secondary in a group (Section 10.4)."""
        if self.is_secondary_in_group():
            raise EnstoSecondaryWriteBlockedError(
                f"Thermostat {self.device_name or self.mac_address} is a secondary in a "
                "primary-secondary group; modifying External Control is blocked to keep it in the group."
            )

    async def _get_external_control_base(self) -> dict[str, Any]:
        """Return cached 19-byte External Control state, reading from device once if needed."""
        cached = self.config_data.get("external_control")
        if isinstance(cached, dict) and cached.get("raw_data"):
            return cached
        fresh = await self.read_external_control()
        if not fresh:
            raise HomeAssistantError(f"Could not read External Control from {self.mac_address}")
        return fresh

    async def write_bt_external_control(
        self,
        *,
        flags_bt: int | None = None,
        abs_floor_bt: float | None = None,
        abs_room_bt: float | None = None,
        abs_power_bt: int | None = None,
        rel_temp_bt: float | None = None,
        rel_power_bt: int | None = None,
        persist: bool = True,
    ) -> bool:
        """Update Bluetooth External Control channel while preserving IO channel bytes (Section 10.7).

        When flags_bt and controller_id do not change, ONLY RAM bytes change on the
        thermostat — zero flash writes take place.
        """
        self._ensure_not_group_secondary()
        base = await self._get_external_control_base()
        if base.get("is_group_secondary_controller"):
            raise EnstoSecondaryWriteBlockedError(
                f"Thermostat {self.mac_address} reports group controllerId={base.get('controller_id')}"
            )

        effective_flags = base["flags_bt"] if flags_bt is None else flags_bt
        if effective_flags == EXT_MODE_OFF:
            ctrl_id = CONTROLLER_ID_NONE
        else:
            ctrl_id = (
                base["controller_id"]
                if base["controller_id"] >= 10
                else CONTROLLER_ID_HA
            )

        payload = encode_external_control(
            base,
            room_max_c=self.model_profile.room_max_c,
            flags_bt=effective_flags,
            controller_id=ctrl_id,
            abs_floor_bt=abs_floor_bt,
            abs_room_bt=abs_room_bt,
            abs_power_bt=abs_power_bt,
            rel_temp_bt=rel_temp_bt,
            rel_power_bt=rel_power_bt,
        )

        if not await self._ble_write(EXTERNAL_CONTROL_UUID, payload, "Bluetooth external control"):
            return False

        updated = decode_external_control(payload)
        if updated:
            # Preserve read-only Active bit expectation optimistically until next RTI poll
            updated["bt_active"] = effective_flags != EXT_MODE_OFF
            self.config_data["external_control"] = updated
            self.config_data["force_control"] = updated

            if persist:
                await self.storage_manager.async_save_external_control_targets(
                    self.mac_address,
                    {
                        "flags_bt": updated["flags_bt"],
                        "abs_floor_bt": updated["abs_floor_bt"],
                        "abs_room_bt": updated["abs_room_bt"],
                        "abs_power_bt": updated["abs_power_bt"],
                        "rel_temp_bt": updated["rel_temp_bt"],
                        "rel_power_bt": updated["rel_power_bt"],
                    },
                )

        async_dispatcher_send(self.hass, f"ensto_config_updated_{self.mac_address}")
        return True

    async def set_bt_absolute_temperature(self, temperature_c: float) -> bool:
        """Set active heating target temperature via RAM-backed Bluetooth Absolute control."""
        heating_mode = "Room"
        if self.coordinator and self.coordinator.data:
            heating_mode = self.coordinator.data.get("heating_mode") or heating_mode
        elif isinstance(self.config_data.get("heating_mode"), dict):
            heating_mode = self.config_data["heating_mode"].get("mode_name", heating_mode)

        if heating_mode == "Power":
            raise HomeAssistantError(
                "Cannot set target temperature while thermostat is in Power duty-cycle mode"
            )

        if heating_mode == "Floor":
            return await self.write_bt_external_control(
                flags_bt=EXT_MODE_ABSOLUTE,
                abs_floor_bt=temperature_c,
                abs_room_bt=min(temperature_c, self.model_profile.room_max_c),
            )
        return await self.write_bt_external_control(
            flags_bt=EXT_MODE_ABSOLUTE,
            abs_room_bt=temperature_c,
            abs_floor_bt=temperature_c,
        )

    async def release_bt_external_control(self) -> bool:
        """Release Bluetooth External Control cleanly (flagsBt=0x00, controllerId=0, Section 10.7)."""
        return await self.write_bt_external_control(flags_bt=EXT_MODE_OFF)

    async def restore_bt_external_control_if_reset(self) -> bool:
        """Restore RAM-backed Bluetooth External Control targets if thermostat restarted (Section 10.6)."""
        if not self.supports_external_control() or self.is_secondary_in_group():
            return False

        stored = await self.storage_manager.async_load_external_control_targets(self.mac_address)
        if not stored:
            return False

        stored_flags = stored.get("flags_bt", EXT_MODE_OFF)
        if stored_flags not in (EXT_MODE_ABSOLUTE, EXT_MODE_RELATIVE):
            return False

        current = self.config_data.get("external_control") or await self.read_external_control()
        if not isinstance(current, dict) or current.get("is_group_secondary_controller"):
            return False

        # Only restore if the device still has HA's Bluetooth external control enabled in Flash,
        # indicating HA was not overridden out-of-band, and any RAM target differs from stored.
        if current.get("flags_bt") != stored_flags:
            return False

        needs_restore = (
            abs(current.get("abs_floor_bt", 5.0) - stored.get("abs_floor_bt", 5.0)) >= 0.05
            or abs(current.get("abs_room_bt", 5.0) - stored.get("abs_room_bt", 5.0)) >= 0.05
            or current.get("abs_power_bt", 0) != stored.get("abs_power_bt", 0)
            or abs(current.get("rel_temp_bt", 0.0) - stored.get("rel_temp_bt", 0.0)) >= 0.05
            or current.get("rel_power_bt", 0) != stored.get("rel_power_bt", 0)
        )
        if not needs_restore:
            return False

        _LOGGER.info(
            "Restoring RAM Bluetooth External Control targets on %s (%s) after device restart",
            self.device_name or "Thermostat",
            self.mac_address,
        )
        return await self.write_bt_external_control(
            flags_bt=stored_flags,
            abs_floor_bt=stored.get("abs_floor_bt"),
            abs_room_bt=stored.get("abs_room_bt"),
            abs_power_bt=stored.get("abs_power_bt"),
            rel_temp_bt=stored.get("rel_temp_bt"),
            rel_power_bt=stored.get("rel_power_bt"),
            persist=False,
        )

    async def write_io_external_control(
        self,
        *,
        flags_io: int | None = None,
        abs_floor_io: float | None = None,
        abs_room_io: float | None = None,
        abs_power_io: int | None = None,
        rel_temp_io: float | None = None,
        rel_power_io: int | None = None,
    ) -> bool:
        """Update wired IO input configuration while preserving Bluetooth External Control bytes."""
        self._ensure_not_group_secondary()
        base = await self._get_external_control_base()

        payload = encode_external_control(
            base,
            room_max_c=self.model_profile.room_max_c,
            flags_io=flags_io,
            abs_floor_io=abs_floor_io,
            abs_room_io=abs_room_io,
            abs_power_io=abs_power_io,
            rel_temp_io=rel_temp_io,
            rel_power_io=rel_power_io,
        )
        if not await self._ble_write(EXTERNAL_CONTROL_UUID, payload, "IO external control"):
            return False

        updated = decode_external_control(payload)
        if updated:
            self.config_data["external_control"] = updated
            self.config_data["force_control"] = updated
        async_dispatcher_send(self.hass, f"ensto_config_updated_{self.mac_address}")
        return True

    async def read_primary_control_data(self) -> Optional[dict[str, Any]]:
        """Read 2- or 3-byte Primary Control Data characteristic (Section 11)."""
        data = await self._ble_read(PRIMARY_CONTROL_DATA_UUID, "primary control data")
        return decode_primary_control_data(data) if data else None

    async def read_secondary_devices(self) -> Optional[dict[str, Any]]:
        """Read Primary Control Data and all Secondary Device Records (Section 11)."""
        if not self.supports_primary_secondary():
            raise HomeAssistantError(
                f"Thermostat {self.device_name or self.mac_address} does not support primary-secondary groups"
            )

        primary = await self.read_primary_control_data()
        if not primary:
            return None
        self.config_data["primary_control"] = primary

        count = int(primary.get("secondary_count", 0))
        secondaries: list[dict[str, Any]] = []
        seen_indices: set[int] = set()

        for _ in range(min(count, 10)):
            raw_rec = await self._ble_read_split(SECONDARY_DEVICE_RECORD_UUID, "secondary device record")
            if not raw_rec:
                break
            rec = decode_secondary_device_record(raw_rec)
            if not rec or rec["index"] in seen_indices:
                break
            seen_indices.add(rec["index"])
            secondaries.append(rec)

        return {
            "role": primary["state_name"],
            "secondary_count": count,
            "max_secondaries": primary.get("max_secondaries"),
            "secondaries": secondaries,
        }
