"""Constants for the Hass Ensto BLE integration (v1.0.0)."""
from __future__ import annotations

from datetime import timedelta

# Domain identifier for Home Assistant
DOMAIN = "hass_ensto_ble"

# Configuration and options keys
CONF_MAC_ADDRESS = "mac_address"
CONF_ADAPTER_SOURCE = "adapter_source"
CONF_CURRENCY = "currency"
LEGACY_CONF_CURRENCY = "Please select a currency for energy cost calculations"
CONF_CONNECTION_MODE = "connection_mode"
CONF_SCAN_INTERVAL = "scan_interval"

DEFAULT_CURRENCY = 1  # EUR
CONNECTION_MODE_PERSISTENT = "persistent"
CONNECTION_MODE_ON_DEMAND = "on_demand"
DEFAULT_CONNECTION_MODE = CONNECTION_MODE_PERSISTENT

# Section 5.5: Thermostat disconnects after 30 s without activity.
# 20 s keepalive holds persistent connections reliably without racing the 30 s cutoff.
DEFAULT_KEEPALIVE_SECONDS = 20
DEFAULT_ON_DEMAND_SECONDS = 120
SCAN_INTERVAL = timedelta(seconds=DEFAULT_KEEPALIVE_SECONDS)

# BLE Manufacturer IDs (Section 4.2)
# Raw bytes 06 28 -> reported as 0x2806 (little-endian) or 0x0628 depending on BLE stack.
MANUFACTURER_ID = 0x2806
MANUFACTURER_IDS = (0x2806, 0x0628)
# Legacy format: raw bytes 02 FF -> 0xFF02 or 0x02FF, first field begins with "Ensto"
LEGACY_MANUFACTURER_IDS = (0xFF02, 0x02FF)
ALL_MANUFACTURER_IDS = MANUFACTURER_IDS + LEGACY_MANUFACTURER_IDS

# Pairing states from BLE advertisement (Section 4.3)
PAIRING_STATE_NORMAL = 0
PAIRING_STATE_PAIRING = 1
PAIRING_STATE_FIRMWARE_UPDATE = 2

# Operating modes from BLE advertisement & Primary Control Data (Section 4.4 & 11)
OPERATING_MODE_UNDEFINED = 0
OPERATING_MODE_NORMAL = 1
OPERATING_MODE_SECONDARY = 2
OPERATING_MODE_PRIMARY = 3
OPERATING_MODE_ORPHAN = 4

OPERATING_MODES = {
    OPERATING_MODE_UNDEFINED: "Undefined",
    OPERATING_MODE_NORMAL: "Normal",
    OPERATING_MODE_SECONDARY: "Secondary",
    OPERATING_MODE_PRIMARY: "Primary",
    OPERATING_MODE_ORPHAN: "Orphan",
}

# Advertised external control status (Section 4.5 & 10.5)
ADVERTISED_EXTERNAL_CONTROL_STATUS = {
    0: "None",
    1: "IO absolute",
    2: "Bluetooth absolute",
    3: "Bluetooth + IO relative",
    4: "IO relative",
    5: "Bluetooth relative",
    6: "Bluetooth absolute + IO relative",
}

# Full 32-bit Alarm Code bit masks (Section 9.6)
ALARM_BIT_MESSAGES = {
    0x0001: "Sensor fault or short circuit",
    0x0002: "Floor temperature below low limit",
    0x0004: "Floor temperature above high limit",
    0x0008: "Invalid vacation configuration",
    0x0010: "Invalid day schedule configuration",
    0x0020: "Floor sensor missing",
    0x0040: "Floor sensor broken",
    0x0080: "Room sensor missing",
    0x0100: "Room sensor broken",
    0x0200: "Invalid floor limits",
    0x0400: "Weekly schedule not set",
    0x0800: "Orphan: secondary has lost its primary",
    0x1000: "Primary-secondary connection problem",
    0x2000: "Removing a secondary failed",
}

# Device active schedule/override modes (Section 9.6)
ACTIVE_MODES = {
    1: "Manual",
    2: "Schedule",
    3: "Vacation",
}

# Heating regulation modes (Section 9.4)
HEATING_MODE_FLOOR = 1
HEATING_MODE_ROOM = 2
HEATING_MODE_COMBINATION = 3
HEATING_MODE_POWER = 4

MODE_MAP = {
    HEATING_MODE_FLOOR: "Floor",
    HEATING_MODE_ROOM: "Room",
    HEATING_MODE_COMBINATION: "Combination",
    HEATING_MODE_POWER: "Power",
}
MODE_NAME_TO_NUMBER = {name: num for num, name in MODE_MAP.items()}

# Supported heating modes per product model (Section 2.2)
SUPPORTED_MODES_ECO16 = {1, 2, 3, 4}
SUPPORTED_MODES_ECO10 = {1, 4}
SUPPORTED_MODES_ELTE6 = {2, 4}
SUPPORTED_MODES_EPHE5 = {2, 4}

# External Control flags & modes (Section 10.4)
EXT_FLAG_ABSOLUTE = 0x01
EXT_FLAG_RELATIVE = 0x02
EXT_FLAG_ENABLE = 0x04
EXT_FLAG_ACTIVE = 0x08  # Read-only; always write 0
EXT_FLAG_WRITE_MASK = 0x07

EXT_MODE_OFF = 0x00
EXT_MODE_ABSOLUTE = EXT_FLAG_ENABLE | EXT_FLAG_ABSOLUTE  # 0x05
EXT_MODE_RELATIVE = EXT_FLAG_ENABLE | EXT_FLAG_RELATIVE  # 0x06

EXTERNAL_CONTROL_MODES = {
    EXT_MODE_OFF: "Off",
    EXT_MODE_ABSOLUTE: "Absolute",
    EXT_MODE_RELATIVE: "Relative",
}
EXTERNAL_CONTROL_MODE_BY_NAME = {name: code for code, name in EXTERNAL_CONTROL_MODES.items()}

# Third-party controller identifier for External Control (Section 10.4)
# 0 = none, 1..9 = reserved for Ensto primary-secondary groups, 10..255 = third-party.
CONTROLLER_ID_NONE = 0
CONTROLLER_ID_HA = 10
RESERVED_GROUP_CONTROLLER_IDS = range(1, 10)

# Primary-Secondary secondary fault codes (Section 11)
SECONDARY_FAULT_MAP = {
    0: "No fault",
    1: "Could not connect",
    2: "Reset ID incorrect",
    3: "Other fault",
}

# NTC Floor Sensor Types (Section 9.4)
FLOOR_SENSOR_TYPE_LABELS = {
    1: "6.8 kΩ",
    2: "10 kΩ",
    3: "12 kΩ",
    4: "15 kΩ",
    5: "20 kΩ",
    6: "33 kΩ",
    7: "47 kΩ",
}

# Verified thermistor curve presets from Ensto application (Section 9.4)
FLOOR_SENSOR_CONFIG = {
    "10 kΩ": {
        "sensor_type": 2,
        "sensor_missing_limit": 4007,
        "sensor_b_value": 3800,
        "pull_up_resistor": 47000,
        "sensor_broken_limit": 100,
        "resistance_25c": 10000,
        "offset": -1,
    },
    "12 kΩ": {
        "sensor_type": 3,
        "sensor_missing_limit": 4007,
        "sensor_b_value": 3600,
        "pull_up_resistor": 47000,
        "sensor_broken_limit": 100,
        "resistance_25c": 12000,
        "offset": -7,
    },
    "15 kΩ": {
        "sensor_type": 4,
        "sensor_missing_limit": 4007,
        "sensor_b_value": 3400,
        "pull_up_resistor": 47000,
        "sensor_broken_limit": 100,
        "resistance_25c": 15000,
        "offset": -5,
    },
    "33 kΩ": {
        "sensor_type": 6,
        "sensor_missing_limit": 4007,
        "sensor_b_value": 4100,
        "pull_up_resistor": 47000,
        "sensor_broken_limit": 100,
        "resistance_25c": 33000,
        "offset": -4,
    },
    "47 kΩ": {
        "sensor_type": 7,
        "sensor_missing_limit": 4007,
        "sensor_b_value": 3850,
        "pull_up_resistor": 47000,
        "sensor_broken_limit": 100,
        "resistance_25c": 47000,
        "offset": -8,
    },
}

# Currency code mapping for Energy Unit characteristic (Section 9.7)
CURRENCY_MAP = {
    1: "EUR",
    2: "SEK",
    3: "NOK",
    4: "RUB",
    5: "USD",
}
CURRENCY_NAME_TO_CODE = {name: code for code, name in CURRENCY_MAP.items()}

CURRENCY_SYMBOLS = {
    1: "€",
    2: "kr",
    3: "kr",
    4: "₽",
    5: "$",
}

DAY_NAMES = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
    7: "Sunday",
}

# Reserved sentinel values (Section 8)
TEMP_NOT_AVAILABLE = 0x7FFF
DELTA_NOT_IN_USE = 0xFF

# GATT Service UUIDs (Section 6.1)
DEVICE_INFORMATION_SERVICE_UUID = "0000180a-0000-1000-8000-00805f9b34fb"
THERMOSTAT_SERVICE_UUID = "f49cefd5-209b-4531-99bd-89fe2909931a"
PRIMARY_SECONDARY_SERVICE_UUID = "f49cefd5-209b-4531-99bd-123456789012"
# Reserved for official Ensto applications — never access (Section 6.1)
FIRMWARE_UPDATE_SERVICE_UUID = "1d14d6ee-fd63-4fa1-bfa4-8f47b42119f0"

# Device Information Service Characteristics (Section 6.2)
DEVICE_NAME_UUID = "00002a00-0000-1000-8000-00805f9b34fb"
MANUFACTURER_NAME_UUID = "00002a29-0000-1000-8000-00805f9b34fb"
MODEL_NUMBER_UUID = "00002a24-0000-1000-8000-00805f9b34fb"
HARDWARE_REVISION_UUID = "00002a27-0000-1000-8000-00805f9b34fb"
SOFTWARE_REVISION_UUID = "00002a28-0000-1000-8000-00805f9b34fb"
MANUFACTURING_DATE_UUID = "00002a85-0000-1000-8000-00805f9b34fb"

# Thermostat Service Characteristics (Section 6.3)
FACTORY_RESET_ID_UUID = "f366dddb-ebe2-43ee-83c0-472ded74c8fa"
DATE_AND_TIME_UUID = "b43f918a-b084-45c8-9b60-df648c4a4a1e"
DAYLIGHT_SAVING_UUID = "e4f66642-ed89-4c73-be57-2158c225bbde"

HEATING_MODE_UUID = "4eb1d6a2-19e0-4809-ba55-4a94e7d9b763"
POWER_CONTROL_CYCLE_UUID = "2cdb1af8-3f3d-4504-b56e-69a2532bc0b8"
FLOOR_LIMITS_UUID = "89b4c78f-6d5e-4cfa-8e81-4eca9738bbfd"
FLOOR_SENSOR_TYPE_UUID = "f561ce1f-61fb-4fa2-8bef-5fecc949b55b"
ADAPTIVE_TEMPERATURE_CONTROL_UUID = "c2dc85e9-47bf-4968-9562-d2e1980ed4e4"
CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID = "1eca4351-b264-4db6-9c59-af4341d6ce69"
ROOM_CALIBRATION_AND_LIMITS_UUID = CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID
EXTERNAL_CONTROL_UUID = "7bd74f74-ffae-452e-bb61-b59b2faf96c9"
FORCE_CONTROL_UUID = EXTERNAL_CONTROL_UUID  # Legacy alias

BOOST_UUID = "ca3c0685-b708-4cd4-a049-5badd10469e7"
VACATION_TIME_UUID = "6584e9c6-4784-41aa-ac09-c899191048ae"
CALENDAR_MODE_UUID = "636d45fd-d7be-491f-966c-380f8631b2c6"
CALENDAR_CONTROL_UUID = "8219bc38-a505-4452-8b6c-165e75cff5db"
CALENDAR_DAY_UUID = "20db94b9-bd18-4f84-bf16-de1163adfd8c"

REAL_TIME_INDICATION_UUID = "66ad3e6b-3135-4ada-bb2b-8b22916b21d4"
ALARM_CODE_UUID = "644b0534-cdc5-4538-8ba5-1408df8849d4"
REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID = "c1686f28-fa1b-4791-9eca-35523fb3597e"
POWER_CONSUMPTION_UUID = REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID
MONITORING_DATA_UUID = "ecc794d2-c790-4abd-88a5-79abf9417908"

LED_BRIGHTNESS_UUID = "0bee30ff-ed95-4747-bf1b-01a60f5ff4fc"
CHILD_LOCK_UUID = "6e3064e2-d9a5-4ca0-9d14-017c59627330"
HEATING_POWER_UUID = "53b7bf87-6cf0-4790-839a-e72d3afbec44"
FLOOR_AREA_UUID = "5c897ab6-354c-443d-9f36-f3f7263868dd"
ENERGY_UNIT_UUID = "ccf1fe7b-d928-45b1-abba-7a915f2f0c64"

# Primary-Secondary Service Characteristics (Section 6.4 & 11)
PRIMARY_CONTROL_DATA_UUID = "cbcc825b-5841-4852-a4f7-e33f539d4f72"
SECONDARY_DEVICE_RECORD_UUID = "81d3b33c-bafd-4f85-9bb2-8eee9c0c6c33"
SECONDARY_DEVICE_REMOVE_UUID = "5ce1b5bd-5f4a-4d02-8f66-6527ef09b582"
SECONDARY_DEVICE_STATE_CHANGE_UUID = "3426622b-9e5c-4ff4-877c-4fc31ea3fd48"
DEVICE_WITHIN_RANGE_UUID = "2c04584f-cf64-4673-b7bd-c8829780b795"
