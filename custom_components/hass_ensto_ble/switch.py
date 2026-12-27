"""Support for Ensto BLE switches (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnstoConfigEntry
from .base_entity import EnstoConfigEntity, EnstoCoordinatorEntity
from .const import DEFAULT_KEEPALIVE_SECONDS
from .data_coordinator import standard_utc_offset

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnstoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switches from a config entry."""
    manager = entry.runtime_data
    coordinator = manager.get_real_time_coordinator()

    switches: list[SwitchEntity] = [
        EnstoBoostSwitch(coordinator, manager),
        EnstoAdaptiveTempSwitch(manager),
        EnstoDaylightSavingSwitch(manager),
        EnstoVacationModeSwitch(manager),
        EnstoCalendarModeSwitch(manager),
        EnstoChildLockSwitch(manager),
    ]
    async_add_entities(switches, False)


class EnstoBoostSwitch(EnstoCoordinatorEntity, SwitchEntity):
    """Representation of Ensto Boost switch backed by coordinator."""

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager)
        self._attr_name = "Boost mode"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_boost_switch"

    @property
    def is_on(self) -> bool:
        """Return True if boost mode is active directly from real-time data."""
        if self.coordinator.data:
            return bool(self.coordinator.data.get("boost_enabled", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the boost on."""
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("boost") or await self._manager.read_boost()
                )
                if settings:
                    await self._manager.write_boost(
                        enabled=True,
                        offset_degrees=settings.get("offset_degrees", 2.0),
                        offset_percentage=settings.get("offset_percentage", 0),
                        duration_minutes=settings.get("setpoint_minutes", 60),
                    )
                    settings["enabled"] = True
                    self._manager.config_data["boost"] = settings
                    if self.coordinator.data is not None:
                        self.coordinator.data["boost_enabled"] = True
                    self.async_write_ha_state()
            if settings:
                await self.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to enable boost mode: %s", err)

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the boost off."""
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("boost") or await self._manager.read_boost()
                )
                if settings:
                    await self._manager.write_boost(
                        enabled=False,
                        offset_degrees=settings.get("offset_degrees", 2.0),
                        offset_percentage=settings.get("offset_percentage", 0),
                        duration_minutes=settings.get("setpoint_minutes", 60),
                    )
                    settings["enabled"] = False
                    self._manager.config_data["boost"] = settings
                    if self.coordinator.data is not None:
                        self.coordinator.data["boost_enabled"] = False
                    self.async_write_ha_state()
            if settings:
                await self.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to disable boost mode: %s", err)


class EnstoAdaptiveTempSwitch(EnstoConfigEntity, SwitchEntity):
    """Representation of Ensto Adaptive Temperature Control switch."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Adaptive temperature control"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_adaptive_temp_switch"

    @property
    def is_on(self) -> bool:
        """Return True if adaptive temperature control is active."""
        return bool(self._manager.config_data.get("adaptive_temp", False))

    async def async_turn_on(self, **kwargs) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_adaptive_temp_control(True)
                if success:
                    self._manager.config_data["adaptive_temp"] = True
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to enable adaptive temperature control: %s", err)

    async def async_turn_off(self, **kwargs) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_adaptive_temp_control(False)
                if success:
                    self._manager.config_data["adaptive_temp"] = False
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to disable adaptive temperature control: %s", err)


class EnstoDaylightSavingSwitch(EnstoConfigEntity, SwitchEntity):
    """Switch for the thermostat's automatic European daylight saving transitions."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Automatic daylight saving"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_daylight_saving_switch"

    @property
    def is_on(self) -> bool:
        dst = self._manager.config_data.get("daylight_saving")
        if dst:
            return bool(dst.get("enabled", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        tz_offset = standard_utc_offset()
        async with self._action_session():
            success = await self._manager.write_daylight_saving(
                enabled=True,
                timezone_offset=tz_offset,
            )
            if success:
                self._manager.config_data["daylight_saving"] = {
                    "enabled": True,
                    "timezone_offset": tz_offset,
                }
                self.async_write_ha_state()
        if success and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        tz_offset = standard_utc_offset()
        async with self._action_session():
            success = await self._manager.write_daylight_saving(
                enabled=False,
                timezone_offset=tz_offset,
            )
            if success:
                self._manager.config_data["daylight_saving"] = {
                    "enabled": False,
                    "timezone_offset": tz_offset,
                }
                self.async_write_ha_state()
        if success and self._manager.coordinator:
            await self._manager.coordinator.async_request_refresh()


class EnstoVacationModeSwitch(EnstoConfigEntity, SwitchEntity):
    """Representation of Ensto Vacation Mode switch."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Vacation mode"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_vacation_mode_switch"
        self._attr_icon = "mdi:palm-tree"

    @property
    def is_on(self) -> bool:
        if self._manager.coordinator and self._manager.coordinator.data:
            if self._manager.coordinator.data.get("active_mode") == "Vacation":
                return True
        vac = self._manager.config_data.get("vacation_time")
        if vac:
            return bool(vac.get("enabled", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("vacation_time")
                    or await self._manager.read_vacation_time()
                )
                if settings:
                    await self._manager.write_vacation_time(
                        time_from=settings["time_from"],
                        time_to=settings["time_to"],
                        offset_temperature=settings["offset_temperature"],
                        offset_percentage=settings["offset_percentage"],
                        enabled=True,
                    )
                    settings["enabled"] = True
                    self._manager.config_data["vacation_time"] = settings
                    self.async_write_ha_state()
                    async_dispatcher_send(
                        self.hass, f"ensto_datetime_update_{self._manager.mac_address}"
                    )
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to enable vacation mode: %s", err)

    async def async_turn_off(self, **kwargs) -> None:
        try:
            async with self._action_session():
                settings = (
                    self._manager.config_data.get("vacation_time")
                    or await self._manager.read_vacation_time()
                )
                if settings:
                    await self._manager.write_vacation_time(
                        time_from=settings["time_from"],
                        time_to=settings["time_to"],
                        offset_temperature=settings["offset_temperature"],
                        offset_percentage=settings["offset_percentage"],
                        enabled=False,
                    )
                    settings["enabled"] = False
                    self._manager.config_data["vacation_time"] = settings
                    self.async_write_ha_state()
                    async_dispatcher_send(
                        self.hass, f"ensto_datetime_update_{self._manager.mac_address}"
                    )
            if settings and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to disable vacation mode: %s", err)


class EnstoCalendarModeSwitch(EnstoConfigEntity, SwitchEntity):
    """Switch enabling the thermostat's built-in weekly schedule (Section 9.5)."""

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_name = "Weekly schedule"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_calendar_mode_switch"
        self._attr_icon = "mdi:calendar-clock"

    @property
    def is_on(self) -> bool:
        if self._manager.coordinator and self._manager.coordinator.data:
            if self._manager.coordinator.data.get("active_mode") in ("Schedule", "Calendar"):
                return True
        cal = self._manager.config_data.get("calendar_mode")
        if cal:
            return bool(cal.get("enabled", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_calendar_mode(True)
                if success:
                    self._manager.config_data["calendar_mode"] = {"enabled": True}
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to enable weekly schedule: %s", err)

    async def async_turn_off(self, **kwargs) -> None:
        try:
            async with self._action_session():
                success = await self._manager.write_calendar_mode(False)
                if success:
                    self._manager.config_data["calendar_mode"] = {"enabled": False}
                    self.async_write_ha_state()
            if success and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to disable weekly schedule: %s", err)


class EnstoChildLockSwitch(EnstoConfigEntity, SwitchEntity):
    """Application-level Child Lock switch preserving the stored PIN (Section 9.7)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:lock-outline"
    _attr_name = "Child lock"

    def __init__(self, manager) -> None:
        super().__init__(manager)
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_child_lock_switch"

    @property
    def is_on(self) -> bool:
        lock = self._manager.config_data.get("child_lock")
        if isinstance(lock, dict):
            return bool(lock.get("enabled", False))
        return False

    async def async_turn_on(self, **kwargs) -> None:
        try:
            async with self._action_session():
                ok = await self._manager.write_child_lock(True)
                if ok:
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to enable child lock: %s", err)

    async def async_turn_off(self, **kwargs) -> None:
        try:
            async with self._action_session():
                ok = await self._manager.write_child_lock(False)
                if ok:
                    self.async_write_ha_state()
            if ok and self._manager.coordinator:
                await self._manager.coordinator.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to disable child lock: %s", err)
