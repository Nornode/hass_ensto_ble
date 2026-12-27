"""Unit tests for v1.0.0 protocol layer (CRC-6, advertisements, models, and GATT codecs)."""
from __future__ import annotations

from custom_components.hass_ensto_ble.protocol import (
    SegmentError,
    crc6,
    decode_alarms,
    decode_calendar_day_record,
    decode_child_lock,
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
    encode_floor_sensor_offset_update,
    encode_led_brightness,
    encode_room_calibration_and_limits,
    encode_room_calibration_only,
    encode_schedule_name,
    get_model_profile,
    normalize_model,
    parse_advertisement,
    reassemble_segments,
    segment_payload,
)
import pytest


def test_crc6_and_single_segment_spec_vector() -> None:
    """Verify Appendix A reference test vector: '123456789' -> CRC6=0x31, header=0xF1."""
    assert crc6(b"123456789") == 0x31
    segments = segment_payload(b"123456789", mtu=247)
    assert segments == [b"\xf1123456789"]
    assert reassemble_segments(segments) == b"123456789"


def test_multi_segment_roundtrip_and_trailing_zeros_preserved() -> None:
    """Verify multi-segment fragmentation at MTU=23 preserves trailing 0x00 bytes."""
    # 49-byte Calendar Day record with 5 trailing disabled (all-zero) slots
    payload = bytes([1, 6, 0, 8, 30, 200, 0, 0, 1]) + (b"\x00" * 40)
    assert len(payload) == 49
    segments = segment_payload(payload, mtu=23)
    # MTU 23 -> 19 payload bytes per segment -> 3 segments (19 + 19 + 11)
    assert len(segments) == 3
    assert segments[0][0] == 0x80
    assert segments[1][0] == 0x00
    assert segments[2][0] == (0x40 | crc6(payload))

    reassembled = reassemble_segments(segments)
    assert len(reassembled) == 49
    assert reassembled == payload


def test_reassemble_rejects_bad_headers_and_checksum() -> None:
    """Verify SegmentError on missing START, mid-START, missing END, and bad CRC-6."""
    with pytest.raises(SegmentError, match="START"):
        reassemble_segments([b"\x40abc"])

    with pytest.raises(SegmentError, match="intermediate"):
        reassemble_segments([b"\x80abc", b"\xc0def"])

    with pytest.raises(SegmentError, match="END"):
        reassemble_segments([b"\x80abc", b"\x00def"])

    bad_crc_seg = bytes([0xC0 | ((crc6(b"123456789") + 1) & 0x3F)]) + b"123456789"
    with pytest.raises(SegmentError, match="CRC-6"):
        reassemble_segments([bad_crc_seg])


def test_advertisement_parsing_current_legacy_and_ota() -> None:
    """Verify current (0x2806/0x0628), legacy (0xFF02), and OTA advertisements (Section 4)."""
    cur = parse_advertisement({0x2806: b"ECO16-BT;1;1;0;"}, "Ensto")
    assert cur is not None
    assert cur.model_normalized == "ECO16BT"
    assert cur.is_pairing is True
    assert cur.operating_mode_name == "Normal"
    assert cur.external_control_status_name == "None"
    assert cur.is_legacy is False

    alt_endian = parse_advertisement({0x0628: b"EPHE5-BT;0;2;2;"}, "Heater")
    assert alt_endian is not None
    assert alt_endian.model_normalized == "EPHE5BT"
    assert alt_endian.is_pairing is False
    assert alt_endian.operating_mode == 2
    assert alt_endian.operating_mode_name == "Secondary"
    assert alt_endian.external_control_status_name == "Bluetooth absolute"

    legacy = parse_advertisement({0xFF02: b"Ensto;ECO10BTW;1;1"}, "Ensto")
    assert legacy is not None
    assert legacy.is_legacy is True
    assert legacy.model_normalized == "ECO10BTW"
    assert legacy.is_pairing is True
    assert legacy.external_control_status is None

    # Invalid legacy without Ensto prefix is rejected
    assert parse_advertisement({0xFF02: b"Other;ECO16BT;1;1"}, "Other") is None

    # Firmware update (OTA) detection via pairingState=2 or OTA local name
    ota_by_state = parse_advertisement({0x2806: b"ECO16BT;2;1;0;"}, "Ensto")
    assert ota_by_state is not None and ota_by_state.is_ota is True and not ota_by_state.is_pairing

    ota_by_name = parse_advertisement({}, "OTA_ECO16")
    assert ota_by_name is not None and ota_by_name.is_ota is True


def test_model_profiles_including_ephe5() -> None:
    """Verify model normalization and capability profiles (Section 2.1-2.3)."""
    assert normalize_model("ephe5-bt\x00") == "EPHE5BT"
    ephe5 = get_model_profile("EPHE5-BT")
    assert ephe5.family == "EPHE5"
    assert ephe5.supported_modes == frozenset({2, 4})  # Room and Power only
    assert ephe5.has_floor_sensor is False
    assert ephe5.has_room_sensor is True
    assert ephe5.supports_groups is True
    assert ephe5.room_max_c == 30.0

    eco10 = get_model_profile("ECO10-BTW")
    assert eco10.supported_modes == frozenset({1, 4})
    assert eco10.has_room_sensor is False
    assert eco10.has_floor_sensor is True

    eco16 = get_model_profile("ECO16BT")
    assert eco16.supported_modes == frozenset({1, 2, 3, 4})
    assert eco16.has_floor_limits is True
    assert eco16.room_max_c == 35.0


def test_device_info_and_factory_reset_id_codecs() -> None:
    """Verify Hardware Revision, Manufacturing Date, Software Revision, and Reset ID codecs."""
    assert decode_hardware_revision(bytes([0x00, 1, 0x2E, 4])) == "1.4"
    assert decode_hardware_revision(bytes([0x00, 0, 0x2E, 0])) is None

    assert decode_manufacturing_date(bytes([19, 11]) + (2025).to_bytes(2, "little")) == "2025-11-19"
    assert decode_manufacturing_date(b"\x00\x00\x00\x00") is None

    sw = decode_software_revision(b"1.14.0;3.2.3.0;0x00000001\x00")
    assert sw["app_version"] == "1.14.0"
    assert sw["ble_stack_version"] == "3.2.3.0"
    assert sw["bootloader_version"] == "0x00000001"

    raw_reset = (0x12345678).to_bytes(4, "little") + bytes([0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA])
    reset_id, mac = decode_factory_reset_id(raw_reset)
    assert reset_id == 0x12345678
    assert mac == "AA:BB:CC:DD:EE:FF"


def test_real_time_indication_19_21_37_bytes_and_alarms() -> None:
    """Verify 19B (FW 1.5), 21B (FW 1.6), and 37B (FW 1.7+) RTI decoding and 32-bit alarms."""
    # Build base 19-byte payload
    base19 = bytearray(19)
    base19[0:2] = (215).to_bytes(2, "little")  # 21.5 °C target
    base19[2] = 45  # targetPower %
    base19[3:5] = (208).to_bytes(2, "little", signed=True)  # 20.8 °C room
    base19[5:7] = (0x7FFF).to_bytes(2, "little", signed=True)  # floor N/A
    base19[7] = 1  # heating ON
    base19[8:12] = (0x0800 | 0x1000).to_bytes(4, "little")  # group orphan + connection problem
    base19[12] = 2  # Schedule
    base19[13] = 2  # Room
    base19[14] = 0  # boost off
    base19[15:17] = (60).to_bytes(2, "little")
    base19[17:19] = (0).to_bytes(2, "little")

    r19 = decode_real_time_indication(bytes(base19))
    assert r19["target_temperature"] == 21.5
    assert r19["target_power"] == 45
    assert r19["room_temperature"] == 20.8
    assert r19["floor_temperature"] is None
    assert r19["active_mode"] == "Schedule"
    assert r19["heating_mode"] == "Room"
    assert r19["dial_power"] is None
    assert r19["output_power"] is None
    assert "Orphan: secondary has lost its primary" in r19["active_alarms"]
    assert "Primary-secondary connection problem" in r19["active_alarms"]
    assert len(decode_alarms(0x3FFF)) == 14

    # 37-byte FW 1.7+ payload with dialPower=55, flagsBt=0x0D (Abs+Enable+Active), outputPower=80
    ext37 = bytearray(base19) + bytearray(18)
    ext37[19] = 55
    ext37[20] = 0x0D  # Bluetooth Absolute Active
    ext37[21] = 0x00
    ext37[22] = 80
    r37 = decode_real_time_indication(bytes(ext37))
    assert r37["dial_power"] == 55
    assert r37["bt_external_active"] is True
    assert r37["external_control_status"] == "Bluetooth absolute"
    assert r37["output_power"] == 80

    # Firmware 1.6.6 real-device quirk: 37-byte buffer where bytes 20..36 are 0xFF padding
    fw166 = bytearray(base19) + bytes([0]) + (b"\xff" * 17)
    r166 = decode_real_time_indication(bytes(fw166))
    assert r166["dial_power"] == 0
    assert r166["external_control_flags_bt"] is None
    assert r166["external_control_status"] is None
    assert r166["output_power"] is None


def test_room_calibration_and_18_byte_setpoint_limits() -> None:
    """Verify 18-byte Setpoint Limits parsing, 0x7FFF mode detection, and encoding."""
    # ELTE6-BT: Floor=0x7FFF, Room=6.0..28.0, Comb=0x7FFF, Power=0..100
    raw = bytearray(18)
    raw[0:2] = (-5).to_bytes(2, "little", signed=True)  # -0.5 °C calibration
    raw[2:4] = (0x7FFF).to_bytes(2, "little", signed=True)
    raw[4:6] = (0x7FFF).to_bytes(2, "little", signed=True)
    raw[6:8] = (60).to_bytes(2, "little", signed=True)
    raw[8:10] = (280).to_bytes(2, "little", signed=True)
    raw[10:12] = (0x7FFF).to_bytes(2, "little", signed=True)
    raw[12:14] = (0x7FFF).to_bytes(2, "little", signed=True)
    raw[14:16] = (0).to_bytes(2, "little", signed=True)
    raw[16:18] = (1000).to_bytes(2, "little", signed=True)

    parsed = decode_room_calibration_and_limits(bytes(raw))
    assert parsed is not None
    assert parsed["calibration_value"] == -0.5
    assert parsed["has_setpoint_limits"] is True
    assert parsed["supported_modes"] == {2, 4}
    assert parsed["limits"]["room"] == {"min": 6.0, "max": 28.0}
    assert parsed["limits"]["floor"] == {"min": None, "max": None}

    assert encode_room_calibration_only(1.2) == (12).to_bytes(2, "little", signed=True)

    updated = encode_room_calibration_and_limits(
        bytes(raw), mode_key="room", min_val=8.0, max_val=26.0, room_hard_max=30.0
    )
    reparsed = decode_room_calibration_and_limits(updated)
    assert reparsed["limits"]["room"] == {"min": 8.0, "max": 26.0}
    assert reparsed["calibration_value"] == -0.5


def test_floor_sensor_offset_preserves_ntc_curve_bytes() -> None:
    """Verify floor sensor offset update modifies only bytes 11-12 (Section 9.4 Caution)."""
    orig = bytearray([2])
    orig += (4007).to_bytes(2, "little")
    orig += (3800).to_bytes(2, "little")
    orig += (47000).to_bytes(2, "little")
    orig += (100).to_bytes(2, "little")
    orig += (10000).to_bytes(2, "little")
    orig += (-1).to_bytes(2, "little", signed=True)

    updated = encode_floor_sensor_offset_update(bytes(orig), 1.5)
    assert updated[:11] == bytes(orig[:11])
    parsed = decode_floor_sensor_config(updated)
    assert parsed["sensor_b_value"] == 3800
    assert parsed["pull_up_resistor"] == 47000
    assert parsed["offset"] == 1.5


def test_power_consumption_and_monitoring_data_8d_13m_unused_filtering() -> None:
    """Verify 8-day, 13-month, and 168-hour history parsing filters 0xFF unused records."""
    # Power consumption: 4B header + 2 valid samples + 23 unused (0xFF)
    pc_raw = bytearray([12, 27, 12, 26])  # 2026-12-27 12:00
    pc_raw += bytes([0, 50, 1, 75]) + (b"\xff\xff" * 23)
    pc = decode_power_consumption(bytes(pc_raw))
    assert pc is not None
    assert len(pc["measurements"]) == 2
    assert pc["measurements"][0]["ratio"] == 50
    assert pc["measurements"][1]["ratio"] == 75

    # Monitoring data: 8 daily (19B) + 13 monthly (28B) + 168 hourly temps (844B) = 891B
    md_raw = bytearray()
    # Daily header + 8 valid samples (0..7 days ago)
    md_raw += bytes([27, 12, 26])
    for d in range(8):
        md_raw += bytes([d, 10 + d])
    assert len(md_raw) == 19

    # Monthly header + 12 valid samples + 1 unused (0xFF)
    md_raw += bytes([12, 26])
    for m in range(12):
        md_raw += bytes([m, 20 + m])
    md_raw += bytes([0xFF, 0xFF])
    assert len(md_raw) == 47

    # Hourly temp header + 1 valid sample + 167 unused (hoursAgo=0xFF)
    md_raw += bytes([12, 27, 12, 26])
    md_raw += bytes([0]) + (225).to_bytes(2, "little", signed=True) + (0x7FFF).to_bytes(2, "little", signed=True)
    md_raw += (b"\xff\x00\x00\x00\x00" * 167)
    assert len(md_raw) == 891

    md = decode_monitoring_data(bytes(md_raw))
    assert md is not None
    assert len(md["daily_power"]) == 8
    assert len(md["monthly_power"]) == 12  # 13th unused 0xFF slot filtered out
    assert len(md["temperature_history"]) == 1
    assert md["temperature_history"][0]["floor_temp"] == 22.5
    assert md["temperature_history"][0]["room_temp"] is None


def test_led_child_lock_schedule_and_primary_secondary_codecs() -> None:
    """Verify LED brightness, Child Lock, Schedule Name/Day, and Primary-Secondary codecs."""
    assert decode_led_brightness(encode_led_brightness(10, 50, 0)) == {
        "red": 10,
        "green": 50,
        "blue": 0,
    }
    assert decode_child_lock(encode_child_lock(True, 4321)) == {"enabled": True, "pin": 4321}

    name_pkt = encode_schedule_name("Winter Eco ÅÄÖ")
    assert len(name_pkt) == 61
    assert decode_schedule_name(name_pkt) == "Winter Eco ÅÄÖ"

    day_pkt = encode_calendar_day_record(
        1,
        [
            {
                "start_hour": 6,
                "start_minute": 30,
                "end_hour": 8,
                "end_minute": 0,
                "temp_offset": 2.0,
                "power_offset": 0,
                "enabled": True,
            }
        ],
    )
    assert len(day_pkt) == 49
    parsed_day = decode_calendar_day_record(day_pkt)
    assert parsed_day["day"] == 1
    assert len(parsed_day["programs"]) == 6
    assert parsed_day["programs"][0]["enabled"] is True
    assert parsed_day["programs"][0]["temp_offset"] == 2.0
    assert parsed_day["programs"][5]["enabled"] is False

    pcd = decode_primary_control_data(bytes([3, 2, 10]))
    assert pcd == {
        "state": 3,
        "state_name": "Primary",
        "secondary_count": 2,
        "max_secondaries": 10,
        "is_secondary_or_orphan": False,
    }

    sec_buf = bytearray(73)
    sec_buf[0:6] = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66])
    sec_buf[6:10] = (999999).to_bytes(4, "little")
    sec_buf[10:21] = b"East Heater"
    sec_buf[70] = 3
    sec_buf[71] = 0
    sec_buf[72] = 0
    sec = decode_secondary_device_record(bytes(sec_buf))
    assert sec["name"] == "East Heater"
    assert sec["fault"] == "No fault"
    assert "reset_id" not in sec
