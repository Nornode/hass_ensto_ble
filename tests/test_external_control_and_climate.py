"""Tests for Developer Guide Section 10 External Control and native ClimateEntity."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import (
    ATTR_PRESET_MODE,
    ATTR_TEMPERATURE,
    DOMAIN as CLIMATE_DOMAIN,
    PRESET_BOOST,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hass_ensto_ble.climate import (
    PRESET_DIAL,
    PRESET_EXTERNAL,
    PRESET_OFFSET,
)
from custom_components.hass_ensto_ble.const import (
    CONTROLLER_ID_HA,
    CONTROLLER_ID_NONE,
    DOMAIN,
    EXT_MODE_ABSOLUTE,
    EXT_MODE_OFF,
    EXT_MODE_RELATIVE,
    EXTERNAL_CONTROL_UUID,
)
from custom_components.hass_ensto_ble.ensto_thermostat_manager import (
    EnstoSecondaryWriteBlockedError,
    EnstoThermostatManager,
)
from custom_components.hass_ensto_ble.protocol import (
    decode_external_control,
    encode_external_control,
    parse_advertisement,
)
from tests.conftest import SAMPLE_REAL_TIME_DATA, TEST_MAC

# Existing IO configuration used in Developer Guide Section 10.8 Examples 1-4:
# absPowerIo=30%, absFloorIo=10.0°C (0x0064), absRoomIo=10.0°C (0x0064), flagsIo=0x05
EXAMPLE_BASE_IO_BYTES = bytes.fromhex("00 1E 32 00 64 00 32 00 64 00 00 00 00 00 00 00 00 05 00")


def test_section_10_8_official_byte_examples() -> None:
    """Verify exact byte-for-byte match with all 4 examples in Developer Guide Section 10.8."""
    # Example 1: Absolute room temperature 21.5 °C over Bluetooth
    ex1 = encode_external_control(
        EXAMPLE_BASE_IO_BYTES,
        abs_room_bt=21.5,
        flags_bt=EXT_MODE_ABSOLUTE,
        controller_id=CONTROLLER_ID_HA,
    )
    assert ex1 == bytes.fromhex("00 1E 32 00 64 00 D7 00 64 00 00 00 00 00 00 00 05 05 0A")

    # Example 1 follow-up: change target to 19.0 °C (only RAM bytes 6-7 change to BE 00)
    ex1_ram = encode_external_control(ex1, abs_room_bt=19.0)
    assert ex1_ram == bytes.fromhex("00 1E 32 00 64 00 BE 00 64 00 00 00 00 00 00 00 05 05 0A")
    # Flash-backed bytes (1, 4-5, 8-9, 12-13, 15, 16, 17, 18) are 100% identical!
    for flash_idx in (1, 4, 5, 8, 9, 12, 13, 15, 16, 17, 18):
        assert ex1_ram[flash_idx] == ex1[flash_idx]

    # Example 2: Relative offset of -3.0 °C over Bluetooth
    ex2 = encode_external_control(
        EXAMPLE_BASE_IO_BYTES,
        rel_temp_bt=-3.0,
        flags_bt=EXT_MODE_RELATIVE,
        controller_id=CONTROLLER_ID_HA,
    )
    assert ex2 == bytes.fromhex("00 1E 32 00 64 00 32 00 64 00 E2 FF 00 00 00 00 06 05 0A")

    # Example 3: Absolute power 40 % in Power mode
    ex3 = encode_external_control(
        EXAMPLE_BASE_IO_BYTES,
        abs_power_bt=40,
        flags_bt=EXT_MODE_ABSOLUTE,
        controller_id=CONTROLLER_ID_HA,
    )
    assert ex3 == bytes.fromhex("28 1E 32 00 64 00 32 00 64 00 00 00 00 00 00 00 05 05 0A")

    # Example 4: Release Bluetooth control (preserving IO bytes!)
    ex4 = encode_external_control(
        ex1,
        abs_room_bt=5.0,
        flags_bt=EXT_MODE_OFF,
        controller_id=CONTROLLER_ID_NONE,
    )
    assert ex4 == bytes.fromhex("00 1E 32 00 64 00 32 00 64 00 00 00 00 00 00 00 00 05 00")


def test_read_only_active_bit_stripped_on_reencode() -> None:
    """Verify read-only Active bit (0x08) set by thermostat is cleared to 0 when writing back."""
    with_active_bits = bytearray(EXAMPLE_BASE_IO_BYTES)
    with_active_bits[16] = 0x05 | 0x08  # BT Absolute + Active
    with_active_bits[17] = 0x05 | 0x08  # IO Absolute + Active
    with_active_bits[18] = 10

    decoded = decode_external_control(bytes(with_active_bits))
    assert decoded["bt_active"] is True
    assert decoded["io_active"] is True
    assert decoded["flags_bt"] == 0x05
    assert decoded["flags_io"] == 0x05

    rewritten = encode_external_control(decoded, abs_room_bt=22.0)
    assert rewritten[16] == 0x05
    assert rewritten[17] == 0x05


async def test_climate_auto_engages_absolute_ram_updates_and_dial_release(
    hass: HomeAssistant,
    mock_ble_client: MagicMock,
) -> None:
    """Test native climate entity auto-engages Bluetooth Absolute and releases on 'dial' preset."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="ECO16BT Office",
        data={"mac_address": TEST_MAC, "adapter_source": "auto", "currency": 1},
        unique_id=TEST_MAC,
    )
    entry.add_to_hass(hass)

    rti_data = {
        **SAMPLE_REAL_TIME_DATA,
        "heating_mode": "Room",
        "heating_mode_number": 2,
        "room_temperature": 20.5,
        "target_temperature": 21.0,
        "relay_active": True,
        "external_control_flags_bt": 0x00,
    }

    written_ec_payloads: list[bytes] = []

    async def fake_ensure_connection(self, force: bool = False):
        self.client = mock_ble_client
        self._authenticated = True
        self.model_number = "ECO16BT"
        self.device_name = "Office"
        self.connected_at = None

    async def fake_ble_write(self, uuid: str, data: bytes | bytearray, label: str = "") -> bool:
        if uuid == EXTERNAL_CONTROL_UUID:
            written_ec_payloads.append(bytes(data))
        return True

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_ensure_connection),
        patch.object(EnstoThermostatManager, "read_software_revision", new=AsyncMock(return_value="1.14.0;3.2.3.0;0x01")),
        patch.object(EnstoThermostatManager, "read_hardware_revision", new=AsyncMock(return_value="1.2")),
        patch.object(EnstoThermostatManager, "read_manufacturing_date", new=AsyncMock(return_value="2025-10-01")),
        patch.object(EnstoThermostatManager, "_ble_read_split", new=AsyncMock(return_value=b"dummy")),
        patch.object(EnstoThermostatManager, "parse_real_time_indication", return_value=rti_data),
        patch.object(EnstoThermostatManager, "async_refresh_config_cache", new=AsyncMock()),
        patch.object(EnstoThermostatManager, "read_date_and_time", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "read_energy_unit", new=AsyncMock(return_value={"currency_code": 1, "price": 0.15})),
        patch.object(
            EnstoThermostatManager,
            "read_external_control",
            new=AsyncMock(return_value=decode_external_control(EXAMPLE_BASE_IO_BYTES)),
        ),
        patch.object(EnstoThermostatManager, "_ble_write", new=fake_ble_write),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        climate_id = ent_reg.async_get_entity_id("climate", DOMAIN, "aa:bb:cc:dd:ee:ff_climate")
        assert climate_id is not None

        state = hass.states.get(climate_id)
        assert state.state == HVACMode.HEAT
        assert state.attributes["hvac_action"] == HVACAction.HEATING
        assert state.attributes["current_temperature"] == 20.5
        assert state.attributes["temperature"] == 21.0
        assert state.attributes["preset_mode"] == PRESET_DIAL

        # 1. Calling set_temperature(22.5) auto-engages Bluetooth Absolute (flagsBt=0x05, controllerId=10)
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {"entity_id": climate_id, ATTR_TEMPERATURE: 22.5},
            blocking=True,
        )
        assert len(written_ec_payloads) == 1
        first_write = written_ec_payloads[0]
        assert first_write[16] == EXT_MODE_ABSOLUTE  # 0x05
        assert first_write[17] == 0x05  # IO flags preserved untouched
        assert first_write[18] == CONTROLLER_ID_HA  # 10
        assert int.from_bytes(first_write[6:8], "little", signed=True) == 225  # 22.5 °C

        # 2. Second set_temperature(19.5) updates ONLY RAM target bytes, zero flash field changes
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {"entity_id": climate_id, ATTR_TEMPERATURE: 19.5},
            blocking=True,
        )
        assert len(written_ec_payloads) == 2
        second_write = written_ec_payloads[1]
        assert int.from_bytes(second_write[6:8], "little", signed=True) == 195
        for flash_idx in (1, 4, 5, 8, 9, 12, 13, 15, 16, 17, 18):
            assert second_write[flash_idx] == first_write[flash_idx]

        # 3. Switching preset to 'offset' sets flagsBt=0x06
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_PRESET_MODE,
            {"entity_id": climate_id, ATTR_PRESET_MODE: PRESET_OFFSET},
            blocking=True,
        )
        assert written_ec_payloads[-1][16] == EXT_MODE_RELATIVE

        # 4. Switching preset to 'dial' releases Bluetooth External Control (flagsBt=0x00, controllerId=0)
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_PRESET_MODE,
            {"entity_id": climate_id, ATTR_PRESET_MODE: PRESET_DIAL},
            blocking=True,
        )
        release_write = written_ec_payloads[-1]
        assert release_write[16] == EXT_MODE_OFF
        assert release_write[18] == CONTROLLER_ID_NONE
        assert release_write[17] == 0x05  # IO preserved!


async def test_power_loss_ram_reset_is_automatically_restored(hass: HomeAssistant) -> None:
    """Test Section 10.6 restart recovery: RAM reset to 5.0 °C is restored from storage."""
    manager = EnstoThermostatManager(hass, TEST_MAC)
    manager.model_number = "ECO16BT"
    manager.sw_version = "1.14.0;3.2.3.0;0x01"
    manager.client = MagicMock(is_connected=True)
    manager._authenticated = True

    # Simulate HA previously commanded 22.5 °C in Bluetooth Absolute mode
    await manager.storage_manager.async_save_external_control_targets(
        TEST_MAC,
        {
            "flags_bt": EXT_MODE_ABSOLUTE,
            "abs_floor_bt": 22.5,
            "abs_room_bt": 22.5,
            "abs_power_bt": 0,
            "rel_temp_bt": 0.0,
            "rel_power_bt": 0,
        },
    )

    # Simulate thermostat after power outage: flagsBt (0x05) & controllerId (10) survived in Flash,
    # while RAM targets reset to default 5.0 °C (50 = 0x32 00)!
    post_power_cut_bytes = encode_external_control(
        EXAMPLE_BASE_IO_BYTES,
        abs_floor_bt=5.0,
        abs_room_bt=5.0,
        flags_bt=EXT_MODE_ABSOLUTE,
        controller_id=CONTROLLER_ID_HA,
    )
    manager.config_data["external_control"] = decode_external_control(post_power_cut_bytes)

    captured: list[bytes] = []

    async def capture_write(uuid: str, data: bytes | bytearray, label: str = "") -> bool:
        captured.append(bytes(data))
        return True

    manager._ble_write = capture_write  # type: ignore[method-assign]

    restored = await manager.restore_bt_external_control_if_reset()
    assert restored is True
    assert len(captured) == 1
    decoded_restored = decode_external_control(captured[0])
    assert decoded_restored["abs_room_bt"] == 22.5
    assert decoded_restored["abs_floor_bt"] == 22.5
    assert decoded_restored["flags_bt"] == EXT_MODE_ABSOLUTE

    # Subsequent check when RAM already matches does NOT write again
    restored_again = await manager.restore_bt_external_control_if_reset()
    assert restored_again is False
    assert len(captured) == 1


async def test_secondary_thermostat_blocks_external_control_writes(hass: HomeAssistant) -> None:
    """Test Section 10.4 Warning: Secondary/Orphan group members block External Control writes."""
    manager = EnstoThermostatManager(hass, TEST_MAC)
    manager.model_number = "ELTE6-BT"
    manager.sw_version = "1.14.0;3.2.3.0;0x01"
    manager.client = MagicMock(is_connected=True)
    manager._authenticated = True
    manager._ble_write = AsyncMock(return_value=True)

    # Case 1: Advertisement operatingMode == 2 (Secondary)
    manager.last_advertisement = parse_advertisement({0x2806: b"ELTE6-BT;0;2;0;"}, "Heater")
    assert manager.is_secondary_in_group() is True
    with pytest.raises(EnstoSecondaryWriteBlockedError):
        await manager.set_bt_absolute_temperature(21.0)
    manager._ble_write.assert_not_awaited()

    # Case 2: External Control controllerId == 1 (Primary-Secondary reserved ID)
    manager.last_advertisement = None
    sec_ec = bytearray(EXAMPLE_BASE_IO_BYTES)
    sec_ec[18] = 1
    manager.config_data["external_control"] = decode_external_control(bytes(sec_ec))
    assert manager.is_secondary_in_group() is True
    with pytest.raises(HomeAssistantError):
        await manager.write_io_external_control(flags_io=EXT_MODE_OFF)
    manager._ble_write.assert_not_awaited()
