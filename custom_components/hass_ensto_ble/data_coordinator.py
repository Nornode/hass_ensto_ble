"""DataUpdateCoordinator for Ensto BLE thermostats (v1.0.0)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONNECTION_MODE_ON_DEMAND,
    DEFAULT_KEEPALIVE_SECONDS,
    REAL_TIME_INDICATION_UUID,
)

_LOGGER = logging.getLogger(__name__)

CONNECT_SETTLE_SECONDS = 3
CONFIG_REFRESH_INTERVAL = 3600  # 60 minutes
CLOCK_SYNC_INTERVAL = 14400     # 4 hours
HISTORY_READ_DELAY = timedelta(minutes=5)


def _utc_offsets() -> tuple[int, int]:
    """Return Home Assistant's UTC offsets in January and July, in minutes."""
    year = dt_util.utcnow().year
    return tuple(
        int(
            datetime(year, month, 15, 12, tzinfo=dt_util.UTC)
            .astimezone(dt_util.DEFAULT_TIME_ZONE)
            .utcoffset()
            .total_seconds()
            // 60
        )
        for month in (1, 7)
    )


def standard_utc_offset() -> int:
    """Return Home Assistant's standard (winter) time UTC offset in minutes."""
    return min(_utc_offsets())


def has_daylight_saving() -> bool:
    """Return True if Home Assistant's time zone uses summer time."""
    january, july = _utc_offsets()
    return january != july


class EnstoDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator managing real-time polling, config caching, clock sync, and RAM target recovery."""

    def __init__(
        self,
        hass: HomeAssistant,
        manager: Any,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        raw_interval = getattr(manager, "scan_interval_seconds", DEFAULT_KEEPALIVE_SECONDS)
        interval_sec = (
            raw_interval
            if isinstance(raw_interval, (int, float)) and not isinstance(raw_interval, bool)
            else DEFAULT_KEEPALIVE_SECONDS
        )
        init_kwargs: dict[str, Any] = {
            "name": f"Ensto BLE {manager.mac_address}",
            "update_interval": timedelta(seconds=interval_sec),
        }
        entry = config_entry if config_entry is not None else getattr(manager, "config_entry", None)
        if isinstance(entry, ConfigEntry):
            init_kwargs["config_entry"] = entry

        super().__init__(hass, _LOGGER, **init_kwargs)
        self.manager = manager
        # Serialize updates and entity/action writes so in-flight polls cannot clobber user commands.
        self.lock = asyncio.Lock()
        self._last_config_refresh: Optional[float] = None
        self._config_refreshed_at: Optional[float] = None
        self._last_clock_sync: Optional[float] = None
        self._time_zone_checked_at: Optional[float] = None
        self._dst_off_warned = False
        self._history_hour: Optional[datetime] = None

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch real-time state and run due maintenance tasks."""
        try:
            await self.manager.ensure_connection()
        except ConfigEntryAuthFailed:
            # Propagate directly so HA triggers the re-authentication flow.
            raise
        except Exception as err:
            raise UpdateFailed(f"Connection failed for {self.manager.mac_address}: {err}") from err

        connected_at = self.manager.connected_at
        if connected_at is not None:
            wait = CONNECT_SETTLE_SECONDS - (time.monotonic() - connected_at)
            if wait > 0:
                _LOGGER.debug(
                    "Waiting %.1fs for %s (%s) to settle after connecting",
                    wait,
                    self.manager.device_name or "device",
                    self.manager.mac_address,
                )
                await asyncio.sleep(wait)

        async with self.lock:
            try:
                return await self._read_data()
            finally:
                if getattr(self.manager, "connection_mode", None) == CONNECTION_MODE_ON_DEMAND:
                    disconnect_fn = getattr(self.manager, "disconnect_session", None)
                    if callable(disconnect_fn):
                        await disconnect_fn()

    async def _read_data(self) -> dict[str, Any]:
        """Read real-time data and periodic maintenance checks under the coordinator lock."""
        raw_data = await self.manager._ble_read_split(
            REAL_TIME_INDICATION_UUID, "real-time indication"
        )
        if not raw_data:
            raise UpdateFailed(f"Failed to read real-time data for {self.manager.mac_address}")

        data = self.manager.parse_real_time_indication(raw_data)
        if not data:
            raise UpdateFailed(f"Failed to parse real-time data for {self.manager.mac_address}")

        now_mono = time.monotonic()
        previous = self.data or {}
        if "power_consumption" in previous:
            data["power_consumption"] = previous["power_consumption"]
        if "monitoring_data" in previous:
            data["monitoring_data"] = previous["monitoring_data"]

        # Refresh slow-changing config cache on connect or every 60 min, and restore RAM targets if reset
        is_new_connection = self.manager.connected_at != self._config_refreshed_at
        if (
            self._last_config_refresh is None
            or is_new_connection
            or now_mono - self._last_config_refresh > CONFIG_REFRESH_INTERVAL
        ):
            try:
                await self.manager.async_refresh_config_cache()
                restore_fn = getattr(self.manager, "restore_bt_external_control_if_reset", None)
                if callable(restore_fn):
                    res = restore_fn()
                    if asyncio.iscoroutine(res):
                        await res
                self._last_config_refresh = now_mono
                self._config_refreshed_at = self.manager.connected_at
            except Exception as err:
                _LOGGER.warning("Error during config refresh for %s: %s", self.manager.mac_address, err)

        # Read power consumption measurements (25h history + current ratio)
        try:
            read_pc = getattr(self.manager, "read_power_consumption", None)
            if callable(read_pc):
                pc_coro = read_pc()
                power_data = await pc_coro if asyncio.iscoroutine(pc_coro) else pc_coro
                if isinstance(power_data, dict) and power_data.get("measurements"):
                    data["power_consumption"] = power_data
        except Exception as err:
            _LOGGER.debug("Error reading power consumption for %s: %s", self.manager.mac_address, err)

        # Read monitoring data (8 days + 13 months + 168h temperature history) once per hour
        history_hour = (dt_util.now() - HISTORY_READ_DELAY).replace(
            minute=0, second=0, microsecond=0
        )
        if history_hour != self._history_hour:
            try:
                read_md = getattr(self.manager, "read_monitoring_data", None)
                if callable(read_md):
                    md_coro = read_md()
                    monitoring_data = await md_coro if asyncio.iscoroutine(md_coro) else md_coro
                    if isinstance(monitoring_data, dict):
                        data["monitoring_data"] = monitoring_data
                        self._history_hour = history_hour
            except Exception as err:
                _LOGGER.debug("Error reading monitoring data for %s: %s", self.manager.mac_address, err)

        # Check time zone offset once per connection
        if self.manager.connected_at != self._time_zone_checked_at:
            await self._check_time_zone()

        # Check if clock sync is due (on connect or every 4 hours)
        if (
            self._last_clock_sync is None
            or now_mono - self._last_clock_sync > CLOCK_SYNC_INTERVAL
        ):
            try:
                date_data = await self.manager.read_date_and_time()
                if date_data:
                    device_utc = datetime(
                        date_data["year"],
                        date_data["month"],
                        date_data["day"],
                        date_data["hour"],
                        date_data["minute"],
                        date_data["second"],
                        tzinfo=dt_util.UTC,
                    )
                    ha_utc = dt_util.utcnow()
                    diff = abs((ha_utc - device_utc).total_seconds())
                    if diff > 60:
                        await self.manager.sync_date_and_time(diff)
                    async_dispatcher_send(
                        self.hass, f"ensto_datetime_update_{self.manager.mac_address}"
                    )
                self._last_clock_sync = now_mono
            except Exception as err:
                _LOGGER.warning("Error during clock sync for %s: %s", self.manager.mac_address, err)

        return data

    async def _check_time_zone(self) -> None:
        """Keep the thermostat's time zone offset at Home Assistant's standard offset."""
        manager = self.manager
        device = manager.device_name or "Unknown Device"
        try:
            config = await manager.read_daylight_saving()
        except Exception as err:
            _LOGGER.debug("Could not check time zone of %s: %s", manager.mac_address, err)
            return
        if not isinstance(config, dict) or "timezone_offset" not in config:
            return

        expected = standard_utc_offset()
        if config["timezone_offset"] != expected:
            try:
                success = await manager.write_daylight_saving(
                    enabled=config["enabled"],
                    winter_to_summer=0,
                    summer_to_winter=0,
                    timezone_offset=expected,
                )
            except Exception as err:
                _LOGGER.debug("Could not correct time zone of %s: %s", manager.mac_address, err)
                return
            if not success:
                return
            _LOGGER.info(
                "Corrected time zone offset on %s (%s) from %d to %d min",
                device,
                manager.mac_address,
                config["timezone_offset"],
                expected,
            )
            config = {
                **config,
                "winter_to_summer_offset": 0,
                "summer_to_winter_offset": 0,
                "timezone_offset": expected,
            }
            manager.config_data["daylight_saving"] = config
            async_dispatcher_send(self.hass, f"ensto_config_updated_{manager.mac_address}")

        self._time_zone_checked_at = manager.connected_at

        if not config["enabled"] and has_daylight_saving():
            if not self._dst_off_warned:
                _LOGGER.warning(
                    "Automatic daylight saving is off on %s (%s): in summer its "
                    "schedules and history are 1 h off from Home Assistant time",
                    device,
                    manager.mac_address,
                )
                self._dst_off_warned = True
        else:
            self._dst_off_warned = False

    async def get_real_time_data(self, max_age_seconds: int = 25) -> dict[str, Any] | None:
        """Backward-compatible helper returning coordinator data."""
        if self.data is None:
            await self.async_refresh()
        return self.data


# Backward compatibility alias
EnstoRealTimeCoordinator = EnstoDataUpdateCoordinator
