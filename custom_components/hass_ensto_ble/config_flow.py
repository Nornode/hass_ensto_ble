"""Config flow, Bluetooth auto-discovery, Re-authentication, and Options flow for Ensto BLE."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_scanner_devices_by_address,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_ADAPTER_SOURCE,
    CONF_CONNECTION_MODE,
    CONF_CURRENCY,
    CONF_MAC_ADDRESS,
    CONNECTION_MODE_ON_DEMAND,
    CONNECTION_MODE_PERSISTENT,
    CURRENCY_MAP,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_CURRENCY,
    DOMAIN,
    LEGACY_CONF_CURRENCY,
)
from .ensto_thermostat_manager import EnstoThermostatManager
from .protocol import parse_advertisement
from .storage_manager import EnstoStorageManager

_LOGGER = logging.getLogger(__name__)

CONNECTION_MODE_OPTIONS = {
    CONNECTION_MODE_PERSISTENT: "Persistent connection (20 s keepalive, fastest response)",
    CONNECTION_MODE_ON_DEMAND: "Connect on demand (120 s poll, allows Ensto mobile app access)",
}


def _discover_adapters_for_mac(hass, mac_address: str) -> dict[str, str]:
    """Return available Bluetooth adapters/proxies seeing `mac_address` plus connectable scanners."""
    from homeassistant.components import bluetooth

    adapters = {"auto": "Auto-Select (Best Bonded / Signal)"}
    try:
        devices_iter = async_scanner_devices_by_address(hass, mac_address, connectable=True)
        devices_list = list(devices_iter) if devices_iter else []
    except Exception:
        devices_list = []

    for dev in devices_list:
        src, _ = EnstoThermostatManager._extract_adapter_sources(dev)
        scanner_name = getattr(dev.scanner, "name", src) if hasattr(dev, "scanner") else src
        rssi = (
            getattr(dev.advertisement, "rssi", "unknown")
            if hasattr(dev, "advertisement")
            else "unknown"
        )
        adapters[src] = f"{scanner_name} ({rssi} dBm)"

    # Connected thermostats stop advertising (Section 4.1), so also include all
    # registered connectable scanners/proxies in Home Assistant.
    async_current_scanners = getattr(bluetooth, "async_current_scanners", None)
    if callable(async_current_scanners):
        try:
            for scanner in async_current_scanners(hass) or []:
                if not getattr(scanner, "connectable", True):
                    continue
                src = getattr(scanner, "source", None)
                if isinstance(src, str) and src and src not in adapters:
                    scanner_name = getattr(scanner, "name", src) or src
                    adapters[src] = f"{scanner_name} ({src})"
        except Exception:
            pass

    return adapters


class EnstoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle config, Bluetooth discovery, and re-authentication flows for Ensto BLE."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_devices: dict[str, str] = {}
        self._mac_address: str | None = None
        self._discovered_model: str | None = None
        self._adapter_source: str = "auto"

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> EnstoOptionsFlowHandler:
        """Return the options flow handler."""
        return EnstoOptionsFlowHandler(config_entry)

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle automatic discovery from Home Assistant's Bluetooth stack."""
        parsed = parse_advertisement(discovery_info.manufacturer_data, discovery_info.name)
        if parsed is None or parsed.is_ota or not parsed.is_pairing:
            return self.async_abort(reason="not_in_pairing_mode")

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        self._mac_address = discovery_info.address
        self._discovered_model = parsed.model_raw
        display_name = f"{parsed.model_raw} ({discovery_info.address})"
        self.context["title_placeholders"] = {"name": display_name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm pairing with a Bluetooth-discovered Ensto thermostat."""
        if user_input is not None:
            return await self.async_step_adapter()

        display_name = f"{self._discovered_model or 'Ensto Thermostat'} ({self._mac_address})"
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": display_name},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Scan for Ensto BLE devices in pairing mode and let user select one."""
        if user_input is not None:
            self._mac_address = user_input[CONF_MAC_ADDRESS]
            await self.async_set_unique_id(self._mac_address)
            self._abort_if_unique_id_configured()
            return await self.async_step_adapter()

        manager = EnstoThermostatManager(self.hass, "")
        manager.setup()

        pairing_devices: dict[str, Any] = {}
        for attempt in range(12):
            pairing_devices = manager.find_devices_in_pairing_mode()
            if pairing_devices:
                break
            if attempt < 11:
                await asyncio.sleep(5)

        if not pairing_devices:
            return self.async_abort(reason="no_devices_found")

        self._discovered_devices = {}
        for addr, (device, adv) in pairing_devices.items():
            rssi = getattr(device, "rssi", None)
            if rssi is None and adv is not None:
                rssi = getattr(adv, "rssi", None)
            dev_name = getattr(device, "name", None) or "Ensto Thermostat"
            if rssi is not None:
                self._discovered_devices[addr] = f"{dev_name} ({addr}) [{rssi} dBm]"
            else:
                self._discovered_devices[addr] = f"{dev_name} ({addr})"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MAC_ADDRESS): vol.In(self._discovered_devices),
                }
            ),
        )

    async def async_step_adapter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select Bluetooth adapter or ESPHome proxy."""
        if user_input is not None:
            self._adapter_source = user_input[CONF_ADAPTER_SOURCE]
            return await self.async_step_currency()

        adapters = _discover_adapters_for_mac(self.hass, self._mac_address or "")
        return self.async_show_form(
            step_id="adapter",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADAPTER_SOURCE, default="auto"): vol.In(adapters),
                }
            ),
        )

    async def async_step_currency(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select energy currency and connection mode, then verify pairing."""
        errors: dict[str, str] = {}
        if user_input is not None and self._mac_address:
            connection_mode = user_input.get(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE)
            manager = EnstoThermostatManager(
                self.hass,
                self._mac_address,
                self._adapter_source,
                connection_mode=connection_mode,
            )
            manager.setup()
            try:
                await manager.ensure_connection(force=True)
                model = manager.model_number or self._discovered_model or "Ensto"
                name = manager.device_name or self._mac_address
            except Exception as err:
                _LOGGER.error("Failed to pair with %s: %s", self._mac_address, err)
                errors["base"] = "cannot_connect"
            else:
                title = f"{model} {name}"
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_MAC_ADDRESS: self._mac_address,
                        CONF_ADAPTER_SOURCE: self._adapter_source,
                        CONF_CURRENCY: user_input[CONF_CURRENCY],
                        CONF_CONNECTION_MODE: connection_mode,
                    },
                    options={
                        CONF_ADAPTER_SOURCE: self._adapter_source,
                        CONF_CURRENCY: user_input[CONF_CURRENCY],
                        CONF_CONNECTION_MODE: connection_mode,
                    },
                )
            finally:
                await manager.cleanup()

        currency_options = dict(CURRENCY_MAP)
        return self.async_show_form(
            step_id="currency",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CURRENCY, default=DEFAULT_CURRENCY): vol.In(currency_options),
                    vol.Required(
                        CONF_CONNECTION_MODE, default=DEFAULT_CONNECTION_MODE
                    ): vol.In(CONNECTION_MODE_OPTIONS),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> FlowResult:
        """Initiate re-authentication after thermostat factory reset."""
        self._mac_address = entry_data.get(CONF_MAC_ADDRESS)
        self._adapter_source = entry_data.get(CONF_ADAPTER_SOURCE, "auto")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Re-read and persist a new Factory Reset ID while thermostat is in pairing mode."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        mac = self._mac_address or reauth_entry.data.get(CONF_MAC_ADDRESS, "")

        if user_input is not None:
            storage = EnstoStorageManager(self.hass)
            # Clear old invalid Reset ID while keeping external control preferences
            existing = await storage.async_load_device_data(mac)
            ext_targets = existing.get("external_control_bt") if existing else None
            await storage.async_remove_device_data(mac)
            if ext_targets:
                await storage.async_save_external_control_targets(mac, ext_targets)

            manager = EnstoThermostatManager(self.hass, mac, self._adapter_source)
            manager.setup()
            try:
                await manager.ensure_connection(force=True)
            except Exception as err:
                _LOGGER.error("Re-authentication failed for %s: %s", mac, err)
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(reauth_entry)
            finally:
                await manager.cleanup()

        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={"mac_address": mac},
            errors=errors,
        )


class EnstoOptionsFlowHandler(config_entries.OptionsFlow):
    """Allow reconfiguring Bluetooth adapter, currency, and connection mode."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage options for an existing Ensto BLE thermostat."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        mac = self._entry.data.get(CONF_MAC_ADDRESS, "")
        current_adapter = self._entry.options.get(
            CONF_ADAPTER_SOURCE, self._entry.data.get(CONF_ADAPTER_SOURCE, "auto")
        )
        current_currency = self._entry.options.get(
            CONF_CURRENCY,
            self._entry.data.get(
                CONF_CURRENCY,
                self._entry.data.get(LEGACY_CONF_CURRENCY, DEFAULT_CURRENCY),
            ),
        )
        current_mode = self._entry.options.get(
            CONF_CONNECTION_MODE,
            self._entry.data.get(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE),
        )

        adapters = _discover_adapters_for_mac(self.hass, mac)
        if current_adapter not in adapters:
            adapters[current_adapter] = f"{current_adapter} (configured)"

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADAPTER_SOURCE, default=current_adapter): vol.In(adapters),
                    vol.Required(CONF_CURRENCY, default=current_currency): vol.In(CURRENCY_MAP),
                    vol.Required(CONF_CONNECTION_MODE, default=current_mode): vol.In(
                        CONNECTION_MODE_OPTIONS
                    ),
                }
            ),
        )
