"""BLE protocol transport, CRC-6 framing, advertisement parsing, and GATT codecs.

Implements the Ensto Thermostat Bluetooth LE Developer Guide v1.0 (November 2026).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from dateutil.relativedelta import relativedelta
from homeassistant.util import dt as dt_util

from .const import (
    ACTIVE_MODES,
    ADVERTISED_EXTERNAL_CONTROL_STATUS,
    ALARM_BIT_MESSAGES,
    CONTROLLER_ID_HA,
    CONTROLLER_ID_NONE,
    DELTA_NOT_IN_USE,
    EXT_FLAG_ACTIVE,
    EXT_FLAG_WRITE_MASK,
    EXT_MODE_ABSOLUTE,
    EXT_MODE_OFF,
    EXT_MODE_RELATIVE,
    EXTERNAL_CONTROL_MODES,
    FLOOR_SENSOR_TYPE_LABELS,
    HEATING_MODE_COMBINATION,
    HEATING_MODE_FLOOR,
    HEATING_MODE_POWER,
    HEATING_MODE_ROOM,
    LEGACY_MANUFACTURER_IDS,
    MANUFACTURER_IDS,
    MODE_MAP,
    OPERATING_MODE_ORPHAN,
    OPERATING_MODE_SECONDARY,
    OPERATING_MODES,
    PAIRING_STATE_FIRMWARE_UPDATE,
    PAIRING_STATE_PAIRING,
    RESERVED_GROUP_CONTROLLER_IDS,
    SECONDARY_FAULT_MAP,
    SUPPORTED_MODES_ECO10,
    SUPPORTED_MODES_ECO16,
    SUPPORTED_MODES_ELTE6,
    SUPPORTED_MODES_EPHE5,
    TEMP_NOT_AVAILABLE,
)

SEGMENT_START = 0x80
SEGMENT_END = 0x40
SEGMENT_CRC_MASK = 0x3F

# Valid measured temperature ranges from protocol specification
ROOM_TEMP_RANGE = (-5.0, 35.0)
FLOOR_TEMP_RANGE = (-5.0, 50.0)


class SegmentError(ValueError):
    """Raised when a segmented BLE message fails framing or CRC-6 checks."""


def crc6(payload: bytes | bytearray) -> int:
    """Compute the 6-bit checksum carried in the END segment header (Section 7.3).

    Uses CRC-16/CCITT-FALSE (polynomial 0x1021, initial value 0xFFFF, no reflection,
    no final XOR) masked to the low 6 bits.
    """
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
            crc &= 0xFFFF
    return crc & SEGMENT_CRC_MASK


def segment_payload(payload: bytes | bytearray, mtu: int = 23) -> list[bytes]:
    """Split a payload into framed BLE segments for a segmented write (Section 7.5).

    Each ATT write holds at most MTU - 3 bytes, minus 1 byte for the segment header
    (MTU - 4 payload bytes per segment).
    """
    raw = bytes(payload)
    effective_mtu = max(23, int(mtu or 23))
    chunk_size = max(1, effective_mtu - 4)
    chunks = [raw[i : i + chunk_size] for i in range(0, len(raw), chunk_size)] or [b""]
    checksum = crc6(raw)

    segments: list[bytes] = []
    last_idx = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        header = 0
        if idx == 0:
            header |= SEGMENT_START
        if idx == last_idx:
            header |= SEGMENT_END | checksum
        segments.append(bytes([header]) + chunk)
    return segments


def reassemble_segments(segments: list[bytes]) -> bytes:
    """Reassemble and verify CRC-6 for a complete list of segments (Section 7.4).

    Never strips trailing 0x00 bytes so fixed-length binary structures stay intact.
    """
    if not segments:
        raise SegmentError("No segments received")

    for idx, seg in enumerate(segments):
        if not seg:
            raise SegmentError(f"Empty segment at index {idx}")
        header = seg[0]
        if idx == 0:
            if not (header & SEGMENT_START):
                raise SegmentError("First segment does not have START bit (0x80) set")
        elif header & SEGMENT_START:
            raise SegmentError(f"Unexpected START bit on intermediate segment {idx}")

        if idx < len(segments) - 1 and (header & SEGMENT_END):
            raise SegmentError(f"Premature END bit on segment {idx}")

    last_header = segments[-1][0]
    if not (last_header & SEGMENT_END):
        raise SegmentError("Last segment does not have END bit (0x40) set")

    payload = b"".join(seg[1:] for seg in segments)
    expected_crc = last_header & SEGMENT_CRC_MASK
    actual_crc = crc6(payload)
    if actual_crc != expected_crc:
        raise SegmentError(
            f"CRC-6 checksum mismatch: expected 0x{expected_crc:02x}, got 0x{actual_crc:02x}"
        )
    return payload


@dataclass(frozen=True, kw_only=True)
class ModelProfile:
    """Static capability profile for an Ensto thermostat model (Section 2)."""

    family: str
    supported_modes: frozenset[int]
    has_floor_sensor: bool
    has_room_sensor: bool
    has_floor_limits: bool
    supports_groups: bool
    room_min_c: float = 5.0
    room_max_c: float = 35.0
    floor_min_c: float = 5.0
    floor_max_c: float = 50.0


MODEL_PROFILES: dict[str, ModelProfile] = {
    "ECO16": ModelProfile(
        family="ECO16",
        supported_modes=frozenset(SUPPORTED_MODES_ECO16),
        has_floor_sensor=True,
        has_room_sensor=True,
        has_floor_limits=True,
        supports_groups=False,
        room_max_c=35.0,
    ),
    "ECO10": ModelProfile(
        family="ECO10",
        supported_modes=frozenset(SUPPORTED_MODES_ECO10),
        has_floor_sensor=True,
        has_room_sensor=False,
        has_floor_limits=False,
        supports_groups=False,
        room_max_c=35.0,
    ),
    "ELTE6": ModelProfile(
        family="ELTE6",
        supported_modes=frozenset(SUPPORTED_MODES_ELTE6),
        has_floor_sensor=False,
        has_room_sensor=True,
        has_floor_limits=False,
        supports_groups=True,
        room_max_c=30.0,
    ),
    "EPHE5": ModelProfile(
        family="EPHE5",
        supported_modes=frozenset(SUPPORTED_MODES_EPHE5),
        has_floor_sensor=False,
        has_room_sensor=True,
        has_floor_limits=False,
        supports_groups=True,
        room_max_c=30.0,
    ),
    "GENERIC": ModelProfile(
        family="GENERIC",
        supported_modes=frozenset(SUPPORTED_MODES_ECO16),
        has_floor_sensor=True,
        has_room_sensor=True,
        has_floor_limits=False,
        supports_groups=False,
        room_max_c=35.0,
    ),
}


def normalize_model(model: str | None) -> str:
    """Normalize a model code case-insensitively and ignoring hyphens (Section 2.1)."""
    if not model:
        return ""
    cleaned = model.split("\x00", 1)[0].strip().upper().replace("-", "").replace(" ", "")
    return cleaned


def get_model_profile(model: str | None) -> ModelProfile:
    """Return the capability profile for a thermostat model code."""
    norm = normalize_model(model)
    for prefix in ("ECO16", "ECO10", "ELTE6", "EPHE5"):
        if norm.startswith(prefix) or prefix in norm:
            return MODEL_PROFILES[prefix]
    return MODEL_PROFILES["GENERIC"]


@dataclass(frozen=True, kw_only=True)
class ParsedAdvertisement:
    """Decoded Ensto BLE advertisement data (Section 4.2-4.6)."""

    model_raw: str
    model_normalized: str
    pairing_state: int
    operating_mode: int
    external_control_status: int | None
    is_legacy: bool
    is_ota: bool

    @property
    def is_pairing(self) -> bool:
        """Return True when thermostat is in pairing mode (blue LED slow blink)."""
        return self.pairing_state == PAIRING_STATE_PAIRING and not self.is_ota

    @property
    def operating_mode_name(self) -> str:
        """Return human-readable operating mode name."""
        return OPERATING_MODES.get(self.operating_mode, "Undefined")

    @property
    def external_control_status_name(self) -> str | None:
        """Return human-readable advertised external control state."""
        if self.external_control_status is None:
            return None
        return ADVERTISED_EXTERNAL_CONTROL_STATUS.get(self.external_control_status, "Unknown")


def parse_advertisement(
    manufacturer_data: dict[int, bytes] | None,
    local_name: str | None = None,
) -> ParsedAdvertisement | None:
    """Parse current (0x2806/0x0628) or legacy (0xFF02/0x02FF) Ensto advertisements."""
    name_is_ota = bool(local_name and local_name.strip().upper().startswith("OTA"))
    mdata = manufacturer_data or {}

    raw_bytes: bytes | None = None
    is_legacy = False
    for company_id in MANUFACTURER_IDS:
        if company_id in mdata:
            raw_bytes = mdata[company_id]
            is_legacy = False
            break

    if raw_bytes is None:
        for company_id in LEGACY_MANUFACTURER_IDS:
            if company_id in mdata:
                raw_bytes = mdata[company_id]
                is_legacy = True
                break

    if raw_bytes is None:
        if name_is_ota:
            return ParsedAdvertisement(
                model_raw="OTA",
                model_normalized="OTA",
                pairing_state=PAIRING_STATE_FIRMWARE_UPDATE,
                operating_mode=0,
                external_control_status=None,
                is_legacy=False,
                is_ota=True,
            )
        return None

    try:
        text = raw_bytes.split(b"\x00", 1)[0].decode("ascii", errors="strict")
    except UnicodeDecodeError:
        return None

    # Trailing ';' produces an empty final token; drop empty trailing token only
    fields = text.split(";")
    if fields and fields[-1] == "":
        fields = fields[:-1]

    if is_legacy:
        # Format: Ensto;<model>;<pairingState>;<operatingMode>;<externalControl>
        if len(fields) < 4 or not fields[0].startswith("Ensto"):
            return None
        offset = 1
    else:
        # Format: <model>;<pairingState>;<operatingMode>;<externalControl>;
        if len(fields) < 3:
            return None
        offset = 0

    try:
        model_raw = fields[offset].strip()
        pairing_state = int(fields[offset + 1])
        operating_mode = int(fields[offset + 2])
        ext_status = (
            int(fields[offset + 3])
            if len(fields) > offset + 3 and fields[offset + 3] != ""
            else None
        )
    except (ValueError, IndexError):
        return None

    is_ota = name_is_ota or pairing_state == PAIRING_STATE_FIRMWARE_UPDATE
    return ParsedAdvertisement(
        model_raw=model_raw,
        model_normalized=normalize_model(model_raw),
        pairing_state=pairing_state,
        operating_mode=operating_mode,
        external_control_status=ext_status,
        is_legacy=is_legacy,
        is_ota=is_ota,
    )


def decode_software_revision(data: bytes) -> dict[str, str | None]:
    """Decode Software Revision string '<app>;<ble_stack>;<bootloader>' (Section 9.1)."""
    raw = data.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    parts = raw.split(";")
    return {
        "raw": raw,
        "app_version": parts[0].strip() if len(parts) >= 1 and parts[0].strip() else raw,
        "ble_stack_version": parts[1].strip() if len(parts) >= 2 and parts[1].strip() else None,
        "bootloader_version": parts[2].strip() if len(parts) >= 3 and parts[2].strip() else None,
    }


def parse_firmware_tuple(sw_version: str | None) -> tuple[int, int, int]:
    """Parse application firmware version into a (major, minor, patch) integer tuple."""
    if not sw_version:
        return (0, 0, 0)
    app_part = sw_version.split(";", 1)[0].strip()
    nums = []
    for piece in app_part.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def decode_hardware_revision(data: bytes) -> str | None:
    """Decode 4-byte Hardware Revision [0x00, major, 0x2E, minor] (Section 9.1).

    Returns None when revision is 0.0 (not known) or malformed.
    """
    if not data or len(data) < 4:
        return None
    major = data[1]
    minor = data[3]
    if major == 0 and minor == 0:
        return None
    return f"{major}.{minor}"


def decode_manufacturing_date(data: bytes) -> str | None:
    """Decode 4-byte Manufacturing Date [day, month, year_le16] to ISO YYYY-MM-DD (Section 9.1)."""
    if not data or len(data) < 4:
        return None
    day = data[0]
    month = data[1]
    year = int.from_bytes(data[2:4], byteorder="little")
    if year == 0 and month == 0 and day == 0:
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def decode_factory_reset_id(data: bytes) -> tuple[int, str | None]:
    """Decode 10-byte Device Factory Reset ID read value (Section 9.2).

    Returns (reset_id, formatted_mac_or_none). Byte offsets 4..9 contain the device
    Bluetooth address in reversed byte order.
    """
    if not data or len(data) < 4:
        raise ValueError("Factory Reset ID response shorter than 4 bytes")
    reset_id = int.from_bytes(data[0:4], byteorder="little")
    mac_str: str | None = None
    if len(data) >= 10:
        reversed_addr = data[4:10][::-1]
        if any(b != 0 for b in reversed_addr):
            mac_str = ":".join(f"{b:02X}" for b in reversed_addr)
    return reset_id, mac_str


def decode_alarms(alarm_code: int) -> list[str]:
    """Decode 32-bit alarm bitfield into human-readable messages (Section 9.6)."""
    return [
        message
        for mask, message in ALARM_BIT_MESSAGES.items()
        if alarm_code & mask
    ]


def describe_external_control_flags(flags_bt: int, flags_io: int) -> str:
    """Return human-readable active external control summary from RTI/EC flag bytes."""
    bt_active = bool(flags_bt & EXT_FLAG_ACTIVE)
    io_active = bool(flags_io & EXT_FLAG_ACTIVE)
    bt_abs = bt_active and bool(flags_bt & 0x01)
    bt_rel = bt_active and bool(flags_bt & 0x02)
    io_abs = io_active and bool(flags_io & 0x01)
    io_rel = io_active and bool(flags_io & 0x02)

    if io_abs:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[1]
    if bt_abs and io_rel:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[6]
    if bt_rel and io_rel:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[3]
    if io_rel:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[4]
    if bt_abs:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[2]
    if bt_rel:
        return ADVERTISED_EXTERNAL_CONTROL_STATUS[5]
    return ADVERTISED_EXTERNAL_CONTROL_STATUS[0]


def decode_real_time_indication(data: bytes) -> dict[str, Any]:
    """Decode Real-Time Indication payload of 19, 21, or 37 bytes (Section 9.6)."""
    if not data or len(data) < 19:
        return {}

    target_raw = int.from_bytes(data[0:2], byteorder="little", signed=False)
    target_temp = None if target_raw == TEMP_NOT_AVAILABLE else target_raw / 10.0

    target_power = data[2]

    room_raw = int.from_bytes(data[3:5], byteorder="little", signed=True)
    room_temp: float | None
    if room_raw == TEMP_NOT_AVAILABLE:
        room_temp = None
    else:
        room_val = room_raw / 10.0
        room_temp = room_val if ROOM_TEMP_RANGE[0] <= room_val <= ROOM_TEMP_RANGE[1] else None

    floor_raw = int.from_bytes(data[5:7], byteorder="little", signed=True)
    floor_temp: float | None
    if floor_raw == TEMP_NOT_AVAILABLE:
        floor_temp = None
    else:
        floor_val = floor_raw / 10.0
        floor_temp = floor_val if FLOOR_TEMP_RANGE[0] <= floor_val <= FLOOR_TEMP_RANGE[1] else None

    relay_active = bool(data[7])
    alarm_code = int.from_bytes(data[8:12], byteorder="little", signed=False)
    active_alarms = decode_alarms(alarm_code)

    active_mode_num = data[12]
    active_mode = ACTIVE_MODES.get(active_mode_num, "Unknown")

    heating_mode_num = data[13]
    heating_mode = MODE_MAP.get(heating_mode_num, "Unknown")

    boost_enabled = bool(data[14])
    boost_setpoint = int.from_bytes(data[15:17], byteorder="little")
    boost_remaining = int.from_bytes(data[17:19], byteorder="little")

    result: dict[str, Any] = {
        "target_temperature": target_temp,
        "target_power": target_power,
        "temperature_setting_percent": target_power,
        "room_temperature": room_temp,
        "floor_temperature": floor_temp,
        "relay_active": relay_active,
        "alarm_code": alarm_code,
        "active_alarms": active_alarms,
        "active_mode_number": active_mode_num,
        "active_mode": active_mode,
        "heating_mode_number": heating_mode_num,
        "heating_mode": heating_mode,
        "boost_enabled": boost_enabled,
        "boost_setpoint_minutes": boost_setpoint,
        "boost_remaining_minutes": boost_remaining,
        "dial_power": None,
        "potentiometer_value": None,
        "external_control_flags_bt": None,
        "external_control_flags_io": None,
        "bt_external_active": False,
        "io_external_active": False,
        "external_control_status": None,
        "output_power": None,
        "payload_length": len(data),
    }

    if len(data) >= 20:
        result["dial_power"] = data[19]
        result["potentiometer_value"] = data[19]

    if len(data) >= 22:
        flags_bt = data[20]
        flags_io = data[21]
        # Firmware 1.6.x pads bytes 20..36 of 37-byte RTI packets with 0xFF; valid flags
        # only use bits 0..3 (0x00..0x0F), with bits 4..7 reserved as 0 (Section 10.4).
        if (flags_bt & 0xF0) == 0 and (flags_io & 0xF0) == 0:
            result["external_control_flags_bt"] = flags_bt
            result["external_control_flags_io"] = flags_io
            result["bt_external_active"] = bool(flags_bt & EXT_FLAG_ACTIVE)
            result["io_external_active"] = bool(flags_io & EXT_FLAG_ACTIVE)
            result["external_control_status"] = describe_external_control_flags(flags_bt, flags_io)

    if len(data) >= 23 and data[22] <= 100:
        result["output_power"] = data[22]

    return result


def decode_room_calibration_and_limits(data: bytes) -> dict[str, Any] | None:
    """Decode 2-byte or 18-byte Room Temperature Calibration and Setpoint Limits (Section 9.4)."""
    if not data or len(data) < 2:
        return None

    calibration_raw = int.from_bytes(data[0:2], byteorder="little", signed=True)
    result: dict[str, Any] = {
        "calibration_value": round(calibration_raw / 10.0, 1),
        "has_setpoint_limits": len(data) >= 18,
        "limits": {},
        "supported_modes": None,
        "raw_data": bytes(data[:18]) if len(data) >= 18 else bytes(data[:2]),
    }

    if len(data) >= 18:
        mode_offsets = [
            (HEATING_MODE_FLOOR, "floor", 2, 4),
            (HEATING_MODE_ROOM, "room", 6, 8),
            (HEATING_MODE_COMBINATION, "combination", 10, 12),
            (HEATING_MODE_POWER, "power", 14, 16),
        ]
        supported: set[int] = set()
        limits: dict[str, dict[str, float | None]] = {}
        for mode_id, key, min_off, max_off in mode_offsets:
            raw_min = int.from_bytes(data[min_off : min_off + 2], byteorder="little", signed=True)
            raw_max = int.from_bytes(data[max_off : max_off + 2], byteorder="little", signed=True)
            if raw_min == TEMP_NOT_AVAILABLE or raw_max == TEMP_NOT_AVAILABLE:
                limits[key] = {"min": None, "max": None}
            else:
                supported.add(mode_id)
                limits[key] = {
                    "min": round(raw_min / 10.0, 1),
                    "max": round(raw_max / 10.0, 1),
                }
        result["limits"] = limits
        if supported:
            result["supported_modes"] = supported

    return result


def encode_room_calibration_only(calibration_c: float) -> bytes:
    """Encode a 2-byte calibration-only write (Section 9.4)."""
    if not (-5.0 <= calibration_c <= 5.0):
        raise ValueError(f"Room calibration must be between -5.0 and +5.0 °C: {calibration_c}")
    raw = int(round(calibration_c * 10))
    return raw.to_bytes(2, byteorder="little", signed=True)


def encode_room_calibration_and_limits(
    current_18b: bytes,
    *,
    calibration_c: float | None = None,
    mode_key: str | None = None,
    min_val: float | None = None,
    max_val: float | None = None,
    room_hard_max: float = 35.0,
) -> bytes:
    """Encode an 18-byte calibration + setpoint limits update preserving other modes (Section 9.4)."""
    if len(current_18b) < 18:
        raise ValueError("Firmware does not support 18-byte setpoint limits")

    buf = bytearray(current_18b[:18])
    if calibration_c is not None:
        buf[0:2] = encode_room_calibration_only(calibration_c)

    if mode_key is not None:
        offsets_and_bounds = {
            "floor": (2, 4, (5.0, 48.0), (7.0, 50.0)),
            "room": (6, 8, (5.0, room_hard_max - 2.0), (7.0, room_hard_max)),
            "combination": (10, 12, (5.0, 33.0), (7.0, 35.0)),
            "power": (14, 16, (0.0, 98.0), (2.0, 100.0)),
        }
        if mode_key not in offsets_and_bounds:
            raise ValueError(f"Unknown setpoint limit mode: {mode_key}")

        min_off, max_off, min_bounds, max_bounds = offsets_and_bounds[mode_key]
        cur_min_raw = int.from_bytes(buf[min_off : min_off + 2], "little", signed=True)
        cur_max_raw = int.from_bytes(buf[max_off : max_off + 2], "little", signed=True)
        if cur_min_raw == TEMP_NOT_AVAILABLE or cur_max_raw == TEMP_NOT_AVAILABLE:
            raise ValueError(f"Mode '{mode_key}' is not supported by this thermostat")

        new_min = cur_min_raw / 10.0 if min_val is None else float(min_val)
        new_max = cur_max_raw / 10.0 if max_val is None else float(max_val)

        if not (min_bounds[0] <= new_min <= min_bounds[1]):
            raise ValueError(f"{mode_key} min must be within {min_bounds}: {new_min}")
        if not (max_bounds[0] <= new_max <= max_bounds[1]):
            raise ValueError(f"{mode_key} max must be within {max_bounds}: {new_max}")
        if new_max - new_min < 2.0:
            raise ValueError(f"{mode_key} max ({new_max}) must be at least 2 units above min ({new_min})")

        buf[min_off : min_off + 2] = int(round(new_min * 10)).to_bytes(2, "little", signed=True)
        buf[max_off : max_off + 2] = int(round(new_max * 10)).to_bytes(2, "little", signed=True)

    return bytes(buf)


def decode_floor_sensor_config(data: bytes) -> dict[str, Any] | None:
    """Decode all 13 bytes of Floor Sensor Type characteristic (Section 9.4)."""
    if not data or len(data) < 13:
        return None
    sensor_type = data[0]
    return {
        "sensor_type": sensor_type,
        "sensor_type_label": FLOOR_SENSOR_TYPE_LABELS.get(sensor_type, f"Type {sensor_type}"),
        "sensor_missing_limit": int.from_bytes(data[1:3], byteorder="little"),
        "sensor_b_value": int.from_bytes(data[3:5], byteorder="little"),
        "pull_up_resistor": int.from_bytes(data[5:7], byteorder="little"),
        "sensor_broken_limit": int.from_bytes(data[7:9], byteorder="little"),
        "resistance_25c": int.from_bytes(data[9:11], byteorder="little"),
        "offset": round(int.from_bytes(data[11:13], byteorder="little", signed=True) / 10.0, 1),
        "raw_data": bytes(data[:13]),
    }


def encode_floor_sensor_offset_update(current_13b: bytes, offset_c: float) -> bytes:
    """Modify only the floor sensor calibration offset (bytes 11-12), keeping NTC parameters intact."""
    if len(current_13b) < 13:
        raise ValueError("Current floor sensor config must be 13 bytes")
    if not (-5.0 <= offset_c <= 5.0):
        raise ValueError(f"Floor sensor calibration offset must be between -5.0 and +5.0 °C: {offset_c}")
    buf = bytearray(current_13b[:13])
    buf[11:13] = int(round(offset_c * 10)).to_bytes(2, byteorder="little", signed=True)
    return bytes(buf)


def decode_external_control(data: bytes) -> dict[str, Any] | None:
    """Decode 19-byte External Control characteristic (Section 10.4)."""
    if not data or len(data) < 19:
        return None

    flags_bt_raw = data[16]
    flags_io_raw = data[17]
    flags_bt_mode = flags_bt_raw & EXT_FLAG_WRITE_MASK
    flags_io_mode = flags_io_raw & EXT_FLAG_WRITE_MASK
    controller_id = data[18]

    return {
        "abs_power_bt": data[0],
        "abs_power_io": data[1],
        "abs_floor_bt": round(int.from_bytes(data[2:4], "little", signed=True) / 10.0, 1),
        "abs_floor_io": round(int.from_bytes(data[4:6], "little", signed=True) / 10.0, 1),
        "abs_room_bt": round(int.from_bytes(data[6:8], "little", signed=True) / 10.0, 1),
        "abs_room_io": round(int.from_bytes(data[8:10], "little", signed=True) / 10.0, 1),
        "rel_temp_bt": round(int.from_bytes(data[10:12], "little", signed=True) / 10.0, 1),
        "rel_temp_io": round(int.from_bytes(data[12:14], "little", signed=True) / 10.0, 1),
        "rel_power_bt": int.from_bytes(data[14:15], "little", signed=True),
        "rel_power_io": int.from_bytes(data[15:16], "little", signed=True),
        "flags_bt_raw": flags_bt_raw,
        "flags_io_raw": flags_io_raw,
        "flags_bt": flags_bt_mode,
        "flags_io": flags_io_mode,
        "bt_mode_name": EXTERNAL_CONTROL_MODES.get(flags_bt_mode, "Off"),
        "io_mode_name": EXTERNAL_CONTROL_MODES.get(flags_io_mode, "Off"),
        "bt_active": bool(flags_bt_raw & EXT_FLAG_ACTIVE),
        "io_active": bool(flags_io_raw & EXT_FLAG_ACTIVE),
        "controller_id": controller_id,
        "is_group_secondary_controller": controller_id in RESERVED_GROUP_CONTROLLER_IDS,
        "status_summary": describe_external_control_flags(flags_bt_raw, flags_io_raw),
        "raw_data": bytes(data[:19]),
    }


def _clamp_int(val: int | float, low: int, high: int) -> int:
    return max(low, min(high, int(round(val))))


def encode_external_control(
    base: dict[str, Any] | bytes | None,
    *,
    room_max_c: float = 35.0,
    abs_power_bt: int | None = None,
    abs_floor_bt: float | None = None,
    abs_room_bt: float | None = None,
    rel_temp_bt: float | None = None,
    rel_power_bt: int | None = None,
    flags_bt: int | None = None,
    controller_id: int | None = None,
    abs_power_io: int | None = None,
    abs_floor_io: float | None = None,
    abs_room_io: float | None = None,
    rel_temp_io: float | None = None,
    rel_power_io: int | None = None,
    flags_io: int | None = None,
) -> bytes:
    """Build a valid 19-byte External Control payload (Section 10.4).

    Preserves all unchanged fields from `base`, masks read-only Active/reserved bits
    out of both flags bytes, and keeps every field within its valid range so the
    thermostat never rejects the write.
    """
    if isinstance(base, (bytes, bytearray)):
        parsed = decode_external_control(bytes(base))
    elif isinstance(base, dict):
        parsed = base
    else:
        parsed = None

    if parsed is None:
        parsed = {
            "abs_power_bt": 0,
            "abs_power_io": 0,
            "abs_floor_bt": 5.0,
            "abs_floor_io": 5.0,
            "abs_room_bt": 5.0,
            "abs_room_io": 5.0,
            "rel_temp_bt": 0.0,
            "rel_temp_io": 0.0,
            "rel_power_bt": 0,
            "rel_power_io": 0,
            "flags_bt": EXT_MODE_OFF,
            "flags_io": EXT_MODE_OFF,
            "controller_id": CONTROLLER_ID_NONE,
        }

    room_max_tenths = int(round(room_max_c * 10))

    p_bt = _clamp_int(parsed["abs_power_bt"] if abs_power_bt is None else abs_power_bt, 0, 100)
    p_io = _clamp_int(parsed["abs_power_io"] if abs_power_io is None else abs_power_io, 0, 100)
    f_bt = _clamp_int((parsed["abs_floor_bt"] if abs_floor_bt is None else abs_floor_bt) * 10, 50, 500)
    f_io = _clamp_int((parsed["abs_floor_io"] if abs_floor_io is None else abs_floor_io) * 10, 50, 500)
    r_bt = _clamp_int((parsed["abs_room_bt"] if abs_room_bt is None else abs_room_bt) * 10, 50, room_max_tenths)
    r_io = _clamp_int((parsed["abs_room_io"] if abs_room_io is None else abs_room_io) * 10, 50, room_max_tenths)
    rt_bt = _clamp_int((parsed["rel_temp_bt"] if rel_temp_bt is None else rel_temp_bt) * 10, -200, 200)
    rt_io = _clamp_int((parsed["rel_temp_io"] if rel_temp_io is None else rel_temp_io) * 10, -200, 200)
    rp_bt = _clamp_int(parsed["rel_power_bt"] if rel_power_bt is None else rel_power_bt, -100, 100)
    rp_io = _clamp_int(parsed["rel_power_io"] if rel_power_io is None else rel_power_io, -100, 100)

    fl_bt = (parsed["flags_bt"] if flags_bt is None else flags_bt) & EXT_FLAG_WRITE_MASK
    fl_io = (parsed["flags_io"] if flags_io is None else flags_io) & EXT_FLAG_WRITE_MASK
    if fl_bt not in (EXT_MODE_OFF, EXT_MODE_ABSOLUTE, EXT_MODE_RELATIVE):
        raise ValueError(f"Invalid Bluetooth external control flags: 0x{fl_bt:02x}")
    if fl_io not in (EXT_MODE_OFF, EXT_MODE_ABSOLUTE, EXT_MODE_RELATIVE):
        raise ValueError(f"Invalid IO external control flags: 0x{fl_io:02x}")

    ctrl = parsed["controller_id"] if controller_id is None else int(controller_id)
    if ctrl in RESERVED_GROUP_CONTROLLER_IDS:
        raise ValueError(f"Controller ID {ctrl} is reserved for Ensto primary-secondary groups")
    if ctrl != 0 and not (10 <= ctrl <= 255):
        ctrl = CONTROLLER_ID_HA

    buf = bytearray(19)
    buf[0] = p_bt
    buf[1] = p_io
    buf[2:4] = f_bt.to_bytes(2, "little", signed=True)
    buf[4:6] = f_io.to_bytes(2, "little", signed=True)
    buf[6:8] = r_bt.to_bytes(2, "little", signed=True)
    buf[8:10] = r_io.to_bytes(2, "little", signed=True)
    buf[10:12] = rt_bt.to_bytes(2, "little", signed=True)
    buf[12:14] = rt_io.to_bytes(2, "little", signed=True)
    buf[14:15] = rp_bt.to_bytes(1, "little", signed=True)
    buf[15:16] = rp_io.to_bytes(1, "little", signed=True)
    buf[16] = fl_bt
    buf[17] = fl_io
    buf[18] = ctrl
    return bytes(buf)


def decode_led_brightness(data: bytes) -> dict[str, int] | None:
    """Decode 3-byte LED Brightness [red, green, blue] 0-100% (Section 9.7)."""
    if not data or len(data) < 3:
        return None
    return {
        "red": min(100, data[0]),
        "green": min(100, data[1]),
        "blue": min(100, data[2]),
    }


def encode_led_brightness(red: int, green: int, blue: int) -> bytes:
    """Encode 3-byte LED Brightness [red, green, blue] 0-100% (Section 9.7)."""
    for label, val in (("red", red), ("green", green), ("blue", blue)):
        if not (0 <= val <= 100):
            raise ValueError(f"LED {label} brightness must be 0..100, got {val}")
    return bytes([int(red), int(green), int(blue)])


def decode_child_lock(data: bytes) -> dict[str, Any] | None:
    """Decode 3-byte Child Lock [enabled, pin_le16] (Section 9.7)."""
    if not data or len(data) < 3:
        return None
    return {
        "enabled": bool(data[0]),
        "pin": int.from_bytes(data[1:3], byteorder="little"),
    }


def encode_child_lock(enabled: bool, pin: int = 0) -> bytes:
    """Encode 3-byte Child Lock [enabled, pin_le16] (Section 9.7)."""
    if not (0 <= pin <= 9999):
        raise ValueError(f"Child lock PIN must be 0..9999, got {pin}")
    return bytes([1 if enabled else 0]) + int(pin).to_bytes(2, byteorder="little")


def decode_schedule_name(data: bytes) -> str | None:
    """Decode 61-byte Calendar Day schedule name record (selector 8, Section 9.5)."""
    if not data or len(data) < 1 or data[0] != 8:
        return None
    raw_name = data[1:61].split(b"\x00", 1)[0]
    return raw_name.decode("utf-8", errors="replace")


def encode_schedule_name(name: str) -> bytes:
    """Encode 61-byte Calendar Day schedule name record (header 8 + 60B UTF-8, Section 9.5)."""
    encoded = name.encode("utf-8")[:59]
    buf = bytearray(61)
    buf[0] = 8
    buf[1 : 1 + len(encoded)] = encoded
    return bytes(buf)


def decode_calendar_day_record(data: bytes) -> dict[str, Any] | None:
    """Decode 49-byte Calendar Day record [day, 6 x 8-byte slots] (Section 9.5)."""
    if not data or len(data) < 1:
        return None
    day_number = data[0]
    if not (1 <= day_number <= 7):
        return None

    # Pad to 49 bytes only if older firmware omitted trailing zero slots; error if misaligned
    if len(data) < 49:
        if (len(data) - 1) % 8 != 0:
            return None
        padded = data.ljust(49, b"\x00")
    else:
        padded = data[:49]

    programs: list[dict[str, Any]] = []
    for i in range(6):
        offset = 1 + i * 8
        temp_offset_raw = int.from_bytes(padded[offset + 4 : offset + 6], "little", signed=True)
        programs.append(
            {
                "start_hour": padded[offset],
                "start_minute": padded[offset + 1],
                "end_hour": padded[offset + 2],
                "end_minute": padded[offset + 3],
                "temp_offset": temp_offset_raw / 100.0,
                "power_offset": int.from_bytes(padded[offset + 6 : offset + 7], "little", signed=True),
                "enabled": bool(padded[offset + 7]),
            }
        )
    return {
        "day": day_number,
        "programs": programs,
    }


def encode_calendar_day_record(day: int, programs: list[dict[str, Any]]) -> bytes:
    """Encode 49-byte Calendar Day record [day, 6 x 8-byte slots] (Section 9.5)."""
    if not (1 <= day <= 7):
        raise ValueError(f"Day must be 1..7, got {day}")
    if len(programs) > 6:
        raise ValueError(f"At most 6 schedule slots allowed per day, got {len(programs)}")

    buf = bytearray(49)
    buf[0] = day
    for i, program in enumerate(programs):
        offset = 1 + i * 8
        for field in (
            "start_hour",
            "start_minute",
            "end_hour",
            "end_minute",
            "temp_offset",
            "power_offset",
            "enabled",
        ):
            if field not in program:
                raise ValueError(f"Missing field '{field}' in slot {i}")
        sh = int(program["start_hour"])
        sm = int(program["start_minute"])
        eh = int(program["end_hour"])
        em = int(program["end_minute"])
        t_off = float(program["temp_offset"])
        p_off = int(program["power_offset"])
        if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
            raise ValueError(f"Invalid slot time in slot {i}")
        if not (-20.0 <= t_off <= 20.0):
            raise ValueError(f"Invalid temp_offset in slot {i}: {t_off}")
        if not (-100 <= p_off <= 100):
            raise ValueError(f"Invalid power_offset in slot {i}: {p_off}")

        buf[offset] = sh
        buf[offset + 1] = sm
        buf[offset + 2] = eh
        buf[offset + 3] = em
        buf[offset + 4 : offset + 6] = int(round(t_off * 100)).to_bytes(2, "little", signed=True)
        buf[offset + 6 : offset + 7] = p_off.to_bytes(1, "little", signed=True)
        buf[offset + 7] = 1 if program["enabled"] else 0
    return bytes(buf)


def decode_power_consumption(data: bytes) -> dict[str, Any] | None:
    """Decode 54-byte Power Consumption history (25 hourly duty ratios, Section 9.6)."""
    if not data or len(data) < 4:
        return None

    padded = data.ljust(54, b"\xff")
    hour, day, month, year = padded[0], padded[1], padded[2], padded[3]
    try:
        header_time = datetime(2000 + year, month, day, hour)
    except ValueError:
        return None

    measurements: list[dict[str, Any]] = []
    for i in range(25):
        offset = 4 + i * 2
        hours_ago = padded[offset]
        ratio = padded[offset + 1]
        if hours_ago == DELTA_NOT_IN_USE or ratio == DELTA_NOT_IN_USE:
            continue
        measurements.append(
            {
                "timestamp": dt_util.as_local(header_time - timedelta(hours=hours_ago)),
                "ratio": min(100, ratio),
            }
        )

    return {
        "timestamp": dt_util.as_local(header_time),
        "measurements": measurements,
    }


def decode_monitoring_data(data: bytes) -> dict[str, Any] | None:
    """Decode 891-byte Monitoring Data (8 days, 13 months, 168 hourly temps, Section 9.6)."""
    if not data or len(data) < 3:
        return None

    result: dict[str, list[dict[str, Any]]] = {
        "daily_power": [],
        "monthly_power": [],
        "temperature_history": [],
    }

    # Section A: daily heating duty, last 8 days (offset 0, 19 bytes: 3B header + 8 * 2B)
    if len(data) >= 19:
        d_day, d_month, d_year = data[0], data[1], data[2]
        try:
            daily_ref = datetime(2000 + d_year, d_month, d_day)
        except ValueError:
            daily_ref = None

        if daily_ref is not None:
            for i in range(8):
                off = 3 + i * 2
                days_ago = data[off]
                ratio_raw = data[off + 1]
                if days_ago == DELTA_NOT_IN_USE:
                    continue
                ts = dt_util.as_local(daily_ref - timedelta(days=days_ago))
                result["daily_power"].append(
                    {
                        "time": ts.isoformat(),
                        "ratio": None if ratio_raw == DELTA_NOT_IN_USE else min(100, ratio_raw),
                    }
                )

    # Section B: monthly heating duty, last 13 months (offset 19, 28 bytes: 2B header + 13 * 2B)
    if len(data) >= 47:
        m_month, m_year = data[19], data[20]
        try:
            monthly_ref = datetime(2000 + m_year, m_month, 1)
        except ValueError:
            monthly_ref = None

        if monthly_ref is not None:
            for i in range(13):
                off = 21 + i * 2
                months_ago = data[off]
                ratio_raw = data[off + 1]
                if months_ago == DELTA_NOT_IN_USE:
                    continue
                ts = dt_util.as_local(monthly_ref - relativedelta(months=months_ago))
                result["monthly_power"].append(
                    {
                        "time": ts.isoformat(),
                        "ratio": None if ratio_raw == DELTA_NOT_IN_USE else min(100, ratio_raw),
                    }
                )

    # Section C: hourly temperatures, last 7 days (offset 47, 844 bytes: 4B header + 168 * 5B)
    if len(data) >= 51:
        t_hour, t_day, t_month, t_year = data[47], data[48], data[49], data[50]
        try:
            temp_ref = datetime(2000 + t_year, t_month, t_day, t_hour)
        except ValueError:
            temp_ref = None

        if temp_ref is not None:
            max_samples = min(168, (len(data) - 51) // 5)
            for i in range(max_samples):
                off = 51 + i * 5
                hours_ago = data[off]
                if hours_ago == DELTA_NOT_IN_USE:
                    continue
                floor_raw = int.from_bytes(data[off + 1 : off + 3], "little", signed=True)
                room_raw = int.from_bytes(data[off + 3 : off + 5], "little", signed=True)
                ts = dt_util.as_local(temp_ref - timedelta(hours=hours_ago))
                result["temperature_history"].append(
                    {
                        "time": ts.isoformat(),
                        "floor_temp": None if floor_raw == TEMP_NOT_AVAILABLE else floor_raw / 10.0,
                        "room_temp": None if room_raw == TEMP_NOT_AVAILABLE else room_raw / 10.0,
                    }
                )

    return result


def decode_primary_control_data(data: bytes) -> dict[str, Any] | None:
    """Decode 2- or 3-byte Primary Control Data characteristic (Section 11)."""
    if not data or len(data) < 2:
        return None
    state = data[0]
    return {
        "state": state,
        "state_name": "Not supported" if state == 0 else OPERATING_MODES.get(state, "Unknown"),
        "secondary_count": data[1],
        "max_secondaries": data[2] if len(data) >= 3 else None,
        "is_secondary_or_orphan": state in (OPERATING_MODE_SECONDARY, OPERATING_MODE_ORPHAN),
    }


def decode_secondary_device_record(data: bytes) -> dict[str, Any] | None:
    """Decode 73-byte Secondary Device Record, redacting Reset ID for UI/actions (Section 11)."""
    if not data or len(data) < 73:
        return None
    # Device address bytes (reversed LE order matching Factory Reset ID convention if nonzero)
    addr_bytes = data[0:6]
    address = ":".join(f"{b:02X}" for b in addr_bytes)
    name = data[10:70].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    model_id = data[70]
    fault_code = data[71]
    index = data[72]
    return {
        "index": index,
        "address": address,
        "name": name,
        "model_id": model_id,
        "fault_code": fault_code,
        "fault": SECONDARY_FAULT_MAP.get(fault_code, f"Unknown ({fault_code})"),
    }
