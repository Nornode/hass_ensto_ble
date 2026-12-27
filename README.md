![GitHub Release](https://img.shields.io/github/v/release/ExMacro/hass_ensto_ble)
![GitHub commit activity](https://img.shields.io/github/commit-activity/m/ExMacro/hass_ensto_ble)
![GitHub License](https://img.shields.io/github/license/ExMacro/hass_ensto_ble)
[![Installs](https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=installs&suffix=%20total&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.hass_ensto_ble.total)](https://github.com/ExMacro/hass_ensto_ble)

# Hass Ensto BLE (`1.0.0`)

Home Assistant custom integration for **Ensto Bluetooth Low Energy thermostats**, built against the official **Ensto Thermostat Bluetooth LE Developer Guide v1.0**.

## Supported Models & Compatibility

- **Home Assistant:** Requires Home Assistant **`2024.11.0`** or newer
- **Supported thermostats:** `ECO16BT` (`ECO16-BT`), `ECO10BTW` (`ECO10-BT`), `ELTE6-BT`, and `EPHE5-BT` (plus generic fallback via runtime GATT capability detection)
- **Firmware compatibility:** Full feature set (including zero-flash-wear RAM Bluetooth External Control) on firmware **`1.7.0+`** (tested live on `1.14.4`). Older firmware such as **`1.6.x`** is supported cleanly with automatic capability gating (`dial` + `boost` presets on `climate`, `0xFF`-padded extended fields filtered); updating older thermostats to `1.14.x` in the Ensto mobile app unlocks RAM External Control.
- **Bluetooth transport:** Local Home Assistant Bluetooth adapters and ESPHome Bluetooth proxies with `habluetooth`-aware scanner pinning, bond-aware failover across multi-proxy setups, and CRC-6 verified segmented GATT transfers
- **Connection modes:** Configurable per thermostat between **Persistent connection** (`20 s` keepalive for instant response) and **Connect on demand** (`120 s` polling so the official Ensto mobile app can connect between polls)

---

## Upgrading from `0.6.x` to `1.0.0` (Breaking Changes)

Version `1.0.0` is a major milestone replacing reverse-engineered logic with the official Ensto BLE specification.

- **Automatic Migration (No Re-Pairing Needed):** Existing `0.6.x` config entries automatically migrate to `ConfigEntry` v2 on startup while preserving your stored `Factory Reset ID` pairing credentials and long-term temperature, power, and Energy Dashboard (`kWh`) statistics.
- **Native `climate` Entity Replaces Generic Thermostat Helper:** Remove any old `generic_thermostat` helper that toggled `Boost mode`. Each thermostat now provides a native `climate.<name>` entity backed by RAM-only Bluetooth External Control (zero flash memory wear).
- **External Control Entities Now Drive Bluetooth (RAM) Instead of Wired IO (Flash):**
  - `select.<name>_external_control_mode` now uses options `Off`, `Absolute`, and `Relative` and controls the **Bluetooth** External Control channel (`controllerId = 10`, RAM targets).
  - Configuration for the physical **wired IO input terminal** is now exposed separately under `select.<name>_io_external_control_mode` and `number.<name>_io_external_control_*` (**disabled by default** in the entity registry).
- **String State Sensors Replaced by Binary Sensors:**
  - `sensor.<name>_relay_state` and `sensor.<name>_boost_state` (`"True"` / `"False"` strings) are automatically removed during migration and replaced by `binary_sensor.<name>_heating`, `binary_sensor.<name>_boost_active`, and `binary_sensor.<name>_problem`.
- **Floor Area Scale Corrected (`÷10 m²`):** `number.<name>_floor_area` now decodes tenths of a square meter per the official specification (`12.5 m²` instead of `125 m²`).
- **Official Terminology:** `Active mode` reports `Manual`, `Schedule`, or `Vacation` (`"Calendar"` renamed to `"Schedule"`), and the non-existent `"Force Control"` heating mode (`5`) has been removed (`Floor`, `Room`, `Combination`, `Power`).
- **Response-Returning Actions:** `hass_ensto_ble.get_calendar_day` now returns structured data directly to Developer Tools and automations (`response_variable`).

---

## Installation & Pairing

### HACS

1. Search for **HASS Ensto BLE** in HACS Integrations and download `1.0.0` (or newer).
2. Restart Home Assistant.

### Pairing a Thermostat

1. Press the pairing button on the thermostat for **0.5–7 seconds** until the **blue LED blinks slowly** (note: holding longer than 7 seconds performs a factory reset!).
2. Home Assistant will **automatically discover** the thermostat under **Settings → Devices & services** (supports both current `0x2806` and legacy `0xFF02` advertisements), or click **Add Integration → Hass Ensto BLE**.
3. Choose a **Bluetooth Adapter / Proxy** (or **Auto-Select (Best Signal)**).
4. Select your **Currency** and **Connection Mode** (`Persistent` or `Connect on demand`). You can change any of these later via **Configure** on the integration entry.

> **Re-authentication after Factory Reset:** If a thermostat is factory-reset (`>7 s` button press), Home Assistant automatically detects the rejected `Factory Reset ID`, stops polling to avoid the 1-minute lockout, and prompts a one-click **Re-authenticate** repair flow.

---

## Native Thermostat (`climate`) & External Control

For thermostats running firmware **1.7 or newer**, `hass_ensto_ble` exposes a native `climate` entity powered by **Bluetooth External Control**:

- **Zero Flash Wear:** Whenever you adjust the target temperature on the `climate` entity, `1.0.0` automatically engages Bluetooth `Absolute` mode (`flagsBt = 0x05`, `controllerId = 10`). All subsequent setpoint changes update **RAM only** on the thermostat, making it completely safe for dynamic spot-price, solar, or occupancy automations.
- **Presets:**
  - **`dial`** — Releases Bluetooth External Control (`flagsBt = 0x00`) and returns temperature control to the physical dial (and any active weekly schedule or vacation period).
  - **`external`** — Direct target temperature control from Home Assistant (RAM).
  - **`offset`** — Relative offset mode (`±20.0 °C` added to the physical dial setpoint in RAM via `number.<name>_external_control_offset`). To temporarily cancel a relative offset in automations without writing flash memory, set the offset to `0.0 °C` rather than toggling modes.
  - **`boost`** — Activates the thermostat's built-in countdown Boost timer.
- **Automatic Power-Outage Recovery:** Because the thermostat stores Bluetooth target temperatures in RAM, a mains power cut resets its RAM target to `5.0 °C` frost protection until the controller writes again. `hass_ensto_ble` persists your active target in Home Assistant storage and **automatically restores it on reconnect** whenever a thermostat restart is detected.

---

## Entities Overview

| Platform | Entities | Notes |
|---|---|---|
| `climate` | Primary thermostat entity | Dynamic min/max bounds from device Setpoint Limits; `dial`, `external`, `offset`, `boost` presets |
| `sensor` | `Target temperature`, `Floor temperature`, `Room temperature`, `Target power` (%), `Dial position` (%, FW 1.6+), `Output power` (%, FW 1.7+), `Current power` (W), `Energy consumption` (kWh), `Power usage` (% duty + history), `Active mode`, `Heating mode`, `Boost setpoint`, `Boost remaining`, `Alarm status`, `External control status`, `Date and time`, `Name`, `Manufacturing date` (disabled by default), `Group role` & `Secondary count` (`ELTE6-BT` / `EPHE5-BT` FW 1.10.2+) | Sensors unavailable on a specific model (e.g. `Room temperature` on `ECO10BTW` or `Floor temperature` on `ELTE6-BT` / `EPHE5-BT`) are automatically omitted |
| `binary_sensor` | `Heating`, `Boost active`, `Problem` (active alarms), `Connectivity` | Replaces legacy v0.6.x string state sensors |
| `select` | `Heating mode`, `Floor sensor type` (`ECO16BT`/`ECO10BTW`), `Energy currency`, `External control mode` (Bluetooth), `IO external control mode` (disabled by default) | Heating modes match model capabilities & 18-byte Setpoint Limits |
| `number` | `Boost duration`, `Boost temperature offset`, `Boost power offset`, `Power control cycle` (`30–180 min`), `Floor temperature min/max` (`ECO16BT` Combination mode), `Room sensor calibration`, `Floor sensor calibration`, `LED brightness red/green/blue` (`0–100%`), `Heating power` (W), `Floor area` (`m²`), `Energy unit price`, `Vacation temperature/power offset`, `External control temperature/power/offset/power offset`, plus disabled-by-default `Setpoint limits` and `IO external control` numbers | Full hardware & UI configuration |
| `switch` | `Boost mode`, `Weekly schedule`, `Vacation mode`, `Adaptive temperature control`, `Automatic daylight saving`, `Child lock` (preserves stored PIN) | |
| `datetime` | `Vacation start`, `Vacation end` | Local time synchronized with device wall clock |
| `button` | `Sync clock` | Immediately synchronizes UTC time and standard timezone offset |

### Primary-Secondary Wireless Groups (`ELTE6-BT` & `EPHE5-BT`)

`ELTE6-BT` and `EPHE5-BT` heaters (firmware `1.10.2+`) can form wireless room groups where one Primary controls up to 10 Secondaries using the External Control register internally. `hass_ensto_ble` automatically detects `Secondary` and `Orphan` roles (from advertisements, `Primary Control Data`, and `controllerId` `1–9`) and **blocks External Control writes** on secondary units so Home Assistant never accidentally removes a heater from its room group.

---

## Actions (Services)

All read actions support Home Assistant action responses (`Developer Tools → Actions` and `response_variable` in automations):

- **`hass_ensto_ble.set_device_time`** — Synchronize UTC clock and standard timezone offset immediately.
- **`hass_ensto_ble.get_calendar_day`** / **`hass_ensto_ble.set_calendar_day`** — Read or write up to 6 schedule offset slots for a single weekday (`1` = Monday … `7` = Sunday).
- **`hass_ensto_ble.get_weekly_schedule`** — Read the UTF-8 schedule name (record `8`) and all 7 daily schedules in a single response.
- **`hass_ensto_ble.set_weekly_schedule`** — Write the schedule name and/or multiple days with a single flash commit:
  ```yaml
  action: hass_ensto_ble.set_weekly_schedule
  target:
    device_id: YOUR_DEVICE_ID
  data:
    name: "Winter Eco"
    days:
      monday:
        - start_hour: 6
          start_minute: 0
          end_hour: 8
          end_minute: 30
          temp_offset: 2.0
          power_offset: 0
          enabled: true
      saturday: []
  ```
- **`hass_ensto_ble.get_monitoring_history`** — Return structured `last_25_hours`, `last_8_days`, and `last_13_months` heating duty ratios plus `hourly_temperatures` (`168` hours).
- **`hass_ensto_ble.list_secondaries`** — Return group role, secondary count, and paired secondary heater status/faults on `ELTE6-BT` / `EPHE5-BT` primary units.

---

## Diagnostics & Troubleshooting

- **Download Diagnostics:** Go to **Settings → Devices & services → Hass Ensto BLE → [Device] → Download diagnostics** to inspect firmware/stack/bootloader versions, hardware revision, manufacturing date, last BLE advertisement, discovered GATT characteristics, and cached settings (with `Factory Reset ID` and `Child Lock PIN` automatically redacted).
- **Single BLE Central Limit:** Ensto thermostats accept **one** BLE connection at a time and stop advertising while connected. If you also want to connect with the official Ensto mobile app without disabling the integration, open **Configure** on the integration entry and switch **Connection mode** to **Connect on demand**.
- **Multi-Adapter & ESPHome Proxy Pinning:** Ensto thermostats store their BLE SMP bond per Bluetooth adapter MAC. In homes with both local BlueZ (`hci0`) and ESPHome Bluetooth proxies, `1.0.0` routes connections directly to your pinned adapter (or remembers the last bonded adapter in `auto` mode) and lists all registered connectable scanners in **Configure** even while a thermostat is actively connected.
- **Bond Mismatch Recovery:** If a thermostat drops immediately during encryption after being paired to another phone/host, remove the MAC address via `bluetoothctl remove XX:XX:XX:XX:XX:XX` on the Bluetooth host, press the thermostat pairing button (`0.5–7 s`), and reconnect.

---

## Development & Testing

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest -v
```
