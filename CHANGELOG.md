# Changelog

All notable changes to **Hass Ensto BLE** are documented in this file.

## [1.0.0] - 2026-12-27

Major milestone release rebuilt against the official **Ensto Thermostat Bluetooth LE Developer Guide v1.0**.

### Breaking Changes
- **ConfigEntry v1 → v2 Automatic Migration:** Existing `0.6.x` entries migrate automatically on startup without re-pairing while preserving stored `Factory Reset ID` credentials and Energy Dashboard statistics.
- **Legacy String Sensors Replaced by Binary Sensors:** `sensor.<name>_relay_state` and `sensor.<name>_boost_state` (`"True"`/`"False"`) are removed during migration and replaced by `binary_sensor.<name>_heating`, `binary_sensor.<name>_boost_active`, and `binary_sensor.<name>_problem`.
- **External Control Channel Split (Bluetooth RAM vs. Wired IO Flash):**
  - `select.<name>_external_control_mode` now controls **Bluetooth** External Control (`Off`, `Absolute`, `Relative`, `controllerId = 10`, RAM targets).
  - Wired **IO input** settings are exposed separately under `select.<name>_io_external_control_mode` and `number.<name>_io_external_control_*` (disabled by default).
- **Floor Area Scale Fixed (`÷10 m²`):** `number.<name>_floor_area` now decodes tenths of a square meter per the official protocol (`12.5 m²` instead of `125 m²`).
- **Official Mode Terminology:** `Active mode` reports `Manual`, `Schedule`, or `Vacation` (`"Calendar"` → `"Schedule"`), and the non-existent `"Force Control"` heating mode (`5`) has been removed.
- **Response-Returning Actions:** `hass_ensto_ble.get_calendar_day` returns structured response data (`SupportsResponse.ONLY`).

### Added
- **Native `climate` Entity (`climate.py`):** Zero-flash-wear RAM Bluetooth External Control (`flagsBt = 0x05`, `controllerId = 10`) auto-engaged on `climate.set_temperature`, with `dial`, `external`, `offset`, and `boost` presets plus automatic RAM target restoration after mains power outages.
- **Protocol & Segmented Transport (`protocol.py`):** `CRC-16/CCITT-FALSE` 6-bit checksum (`crc6`), `MTU - 4` segmented read/write framing without trailing-zero stripping, current (`0x2806`/`0x0628`) & legacy (`0xFF02`/`0x02FF`) advertisement parsing, `OTA` mode detection, 32-bit alarm bitmasks (`14` bits), and normalized model profiles (`ECO16BT`, `ECO10BTW`, `ELTE6-BT`, `EPHE5-BT`) with runtime 18-byte `Setpoint Limits` overrides.
- **Flows & Lifecycle:** Bluetooth auto-discovery (`async_step_bluetooth`), `ConfigEntryAuthFailed` lockout protection + one-click `reauth` flow, `OptionsFlow` (adapter/proxy, currency, `Persistent` `20 s` vs. `Connect on demand` `120 s`), and redacted `diagnostics.py`.
- **New Entities:**
  - `binary_sensor`: `Heating`, `Boost active`, `Problem` (with `alarm_code` & `active_alarms`), `Connectivity`.
  - `sensor`: `Target power`, `Dial position`, `Output power`, `External control status`, `Manufacturing date` (disabled by default), `Group role` & `Secondary count` (`ELTE6-BT` / `EPHE5-BT` FW `1.10.2+`).
  - `number` / `select` / `switch` / `button`: `Power control cycle`, `Floor sensor calibration`, `LED brightness` (`R/G/B`), per-mode `Setpoint limits` (disabled by default), Bluetooth & wired IO External Control entities, `Energy currency`, `Child lock` (PIN-preserving), and `Sync clock` button.
- **Primary-Secondary Group Safety Guard:** Detects `Secondary`/`Orphan` group members (`ELTE6-BT`/`EPHE5-BT`) and blocks External Control writes so Home Assistant cannot detach a secondary heater from its room group.
- **Actions (`services.yaml`):** Added `get_weekly_schedule`, `set_weekly_schedule`, `get_monitoring_history`, and `list_secondaries` alongside `set_device_time`, `get_calendar_day`, and `set_calendar_day`.

### Fixed
- **Multi-Adapter & `habluetooth` Scanner Pinning:** Added `_EnstoBleakClient` (`BleakClientWithServiceCache` subclass) and shared bond/failover state across `ConfigEntryNotReady` retries so Home Assistant's `HaBleakClientWrapper` honors pinned/bonded ESPHome proxies instead of silently hijacking connections onto unbonded local BlueZ adapters.
- **Firmware `1.6.x` Compatibility:** Filtered `0xFF` padding in extended 37-byte `Real-Time Indication` bytes and gated 19-byte External Control on `FW >= 1.7.0`.
- **Options Flow Scanner Visibility:** Included all registered connectable Bluetooth scanners in **Configure** even when a thermostat is actively connected and not advertising.
- **Hardware Revision, Power History & Monitoring Data:** Fixed `[0x00, major, '.', minor]` hardware revision parsing, `hoursAgo == 0xFF` filtering, and full 8-day / 13-month / 168-hour history decoding.
