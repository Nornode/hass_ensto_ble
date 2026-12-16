"""Support for Ensto BLE datetime entities."""
import logging
from datetime import datetime, timedelta

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers import entity_registry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers import device_registry as dr
from asyncio import sleep

from .base_entity import EnstoConfigEntity
from .const import DOMAIN
from . import EnstoConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(seconds=30)

async def async_setup_entry(
    hass: HomeAssistant, # Home Assistant instance
    entry: EnstoConfigEntry, # Config entry containing device info like MAC address
    async_add_entities: AddEntitiesCallback, # Callback to register new entities
) -> None:
    """Set up Ensto datetime entities from a config entry."""
    manager = entry.runtime_data
    
    # Create and add vacation start/end datetime entities
    async_add_entities([
        EnstoVacationDateTimeEntity(manager, 'start'),
        EnstoVacationDateTimeEntity(manager, 'end'),
    ], False)

class EnstoVacationDateTimeEntity(EnstoConfigEntity, DateTimeEntity):
    """DateTime entity for Ensto vacation mode start and end times."""
   
    # Class attributes that apply to all instances
    _attr_has_entity_name = True  # Use the device name as a prefix
    _attr_entity_category = EntityCategory.CONFIG  # Show in configuration section in UI and make editable
    _attr_should_poll = False  # Disable polling - rely on signals instead

    def __init__(self, manager, date_type):
        """Initialize the DateTime entity."""
        super().__init__(manager)
        self._date_type = date_type
        
        # Set up entity attributes
        self._attr_name = f"Vacation {date_type}"
        self._attr_unique_id = f"{dr.format_mac(self._manager.mac_address)}_vacation_{date_type}_datetime"
        self._attr_icon = "mdi:calendar-clock"

    @property
    def native_value(self) -> datetime | None:
        """Return vacation start/end datetime from config cache."""
        vac = self._manager.config_data.get("vacation_time")
        if vac:
            return vac.get("time_from" if self._date_type == "start" else "time_to")
        return None

    async def async_added_to_hass(self) -> None:
        """Set up the entity when added to HA."""
        await super().async_added_to_hass()
        
        # Subscribe to signal updates
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"ensto_datetime_update_{self._manager.mac_address}",
                self._handle_datetime_update
            )
        )

    @callback
    def _handle_datetime_update(self) -> None:
        """Handle dispatched updates."""
        self.async_write_ha_state()

    async def async_set_value(self, value: datetime) -> None:
       """Update the datetime value and write to device."""
       try:
           async with self._coordinator_lock():
               # Fetch current settings from cache or device
               current_settings = self._manager.config_data.get("vacation_time") or await self._manager.read_vacation_time()
               if not current_settings:
                   _LOGGER.error("Failed to read current vacation settings")
                   return

               # Determine which value to update
               time_from = value if self._date_type == 'start' else current_settings['time_from']
               time_to = value if self._date_type == 'end' else current_settings['time_to']

               # Validate that start time is before end time
               if time_from >= time_to:
                   if self._date_type == 'start':
                       _LOGGER.warning(
                           "Vacation end date (%s) is not after new start (%s); "
                           "automatically advancing end to start + 7 days",
                           time_to, time_from,
                       )
                       time_to = time_from + timedelta(days=7)
                   else:
                       _LOGGER.error("Invalid vacation time: end time must be after start time")
                       self.async_write_ha_state()
                       return

               # Get temperature and power offset values using entity registry
               registry = entity_registry.async_get(self.hass)

               formatted_mac = dr.format_mac(self._manager.mac_address)
               temp_unique_id = f"{formatted_mac}_vacation_temp_offset"
               power_unique_id = f"{formatted_mac}_vacation_power_offset"

               temp_offset_entity_id = registry.async_get_entity_id("number", DOMAIN, temp_unique_id)
               power_offset_entity_id = registry.async_get_entity_id("number", DOMAIN, power_unique_id)

               temp_state = self.hass.states.get(temp_offset_entity_id) if temp_offset_entity_id else None
               power_state = self.hass.states.get(power_offset_entity_id) if power_offset_entity_id else None

               temp_value = float(temp_state.state) if temp_state and temp_state.state not in ['unknown', 'unavailable'] else current_settings['offset_temperature']
               power_value = int(float(power_state.state)) if power_state and power_state.state not in ['unknown', 'unavailable'] else current_settings['offset_percentage']

               success = await self._manager.write_vacation_time(
                   time_from=time_from,
                   time_to=time_to,
                   offset_temperature=temp_value,
                   offset_percentage=power_value,
                   enabled=current_settings.get('enabled', False)
               )

               if success:
                   # After writing, read back the values to ensure synchronization
                   await sleep(0.5)
                   verify_settings = await self._manager.read_vacation_time()
                   if verify_settings:
                       self._manager.config_data["vacation_time"] = verify_settings
                   else:
                       _LOGGER.error("Failed to verify vacation time update")
               else:
                   _LOGGER.error("Failed to update vacation %s time", self._date_type)

               self.async_write_ha_state()
           if self._manager.coordinator:
               await self._manager.coordinator.async_request_refresh()

       except Exception as e:
           _LOGGER.error("Error updating vacation time: %s", e)
           self.async_write_ha_state()
           raise
