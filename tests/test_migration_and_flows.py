"""Tests for v1->v2 migration, BLE discovery/reauth/options flows, actions, diagnostics, and metadata."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.exc import BleakError
from homeassistant.config_entries import SOURCE_BLUETOOTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import yaml

from custom_components.hass_ensto_ble.const import (
    CONF_ADAPTER_SOURCE,
    CONF_CONNECTION_MODE,
    CONF_CURRENCY,
    CONF_MAC_ADDRESS,
    CONNECTION_MODE_ON_DEMAND,
    DOMAIN,
    LEGACY_CONF_CURRENCY,
)
from custom_components.hass_ensto_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.hass_ensto_ble.ensto_thermostat_manager import EnstoThermostatManager
from custom_components.hass_ensto_ble.storage_manager import EnstoStorageManager
from tests.conftest import SAMPLE_REAL_TIME_DATA, TEST_MAC

COMPONENT_DIR = (
    Path(__file__).resolve().parents[1] / "custom_components" / "hass_ensto_ble"
)


def test_metadata_json_and_services_yaml_valid() -> None:
    """Validate manifest.json (1.0.0), strings.json, translations/en.json, and services.yaml."""
    manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.0"
    assert manifest["domain"] == DOMAIN
    assert any(m["manufacturer_id"] == 10246 for m in manifest["bluetooth"])

    strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
    en_trans = json.loads(
        (COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert strings == en_trans
    assert "reauth_confirm" in strings["config"]["step"]
    assert "bluetooth_confirm" in strings["config"]["step"]

    services = yaml.safe_load((COMPONENT_DIR / "services.yaml").read_text(encoding="utf-8"))
    for expected_svc in (
        "set_device_time",
        "get_calendar_day",
        "set_calendar_day",
        "get_weekly_schedule",
        "set_weekly_schedule",
        "get_monitoring_history",
        "list_secondaries",
    ):
        assert expected_svc in services


async def test_v1_to_v2_migration_preserves_pairing_and_cleans_legacy_string_sensors(
    hass: HomeAssistant,
    mock_ble_client: MagicMock,
) -> None:
    """Test seamless v1 (0.6.x) -> v2 (1.0.0) ConfigEntry and EntityRegistry migration."""
    v1_entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        title="ECO16BT Bathroom",
        data={
            "mac_address": TEST_MAC,
            "adapter_source": "btproxy-office",
            LEGACY_CONF_CURRENCY: 2,  # SEK
        },
        unique_id=None,
    )
    v1_entry.add_to_hass(hass)

    # Pre-save Factory Reset ID as 0.6.x did
    storage = EnstoStorageManager(hass)
    await storage.async_save_device_data(TEST_MAC, 987654321)

    # Pre-populate legacy 0.6.x string sensors AND core temperature/energy sensors
    ent_reg = er.async_get(hass)
    relay_ent = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_relay_state", config_entry=v1_entry
    )
    boost_ent = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_boost_state", config_entry=v1_entry
    )
    energy_ent = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_energy_consumption", config_entry=v1_entry
    )

    async def fake_ensure_connection(self, force: bool = False):
        self.client = mock_ble_client
        self._authenticated = True
        self.model_number = "ECO16BT"
        self.device_name = "Bathroom"
        self.connected_at = None

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_ensure_connection),
        patch.object(EnstoThermostatManager, "read_software_revision", new=AsyncMock(return_value="1.14.0;3.2.3.0;0x01")),
        patch.object(EnstoThermostatManager, "read_hardware_revision", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "read_manufacturing_date", new=AsyncMock(return_value="2024-05-12")),
        patch.object(EnstoThermostatManager, "_ble_read_split", new=AsyncMock(return_value=b"dummy")),
        patch.object(EnstoThermostatManager, "parse_real_time_indication", return_value=dict(SAMPLE_REAL_TIME_DATA)),
        patch.object(EnstoThermostatManager, "async_refresh_config_cache", new=AsyncMock()),
        patch.object(EnstoThermostatManager, "read_date_and_time", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "read_energy_unit", new=AsyncMock(return_value={"currency_code": 2, "price": 1.20})),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(v1_entry.entry_id)
        await hass.async_block_till_done()

        assert v1_entry.state is ConfigEntryState.LOADED
        assert v1_entry.version == 2
        assert v1_entry.unique_id == TEST_MAC
        assert v1_entry.data[CONF_CURRENCY] == 2
        assert LEGACY_CONF_CURRENCY not in v1_entry.data
        assert v1_entry.options[CONF_ADAPTER_SOURCE] == "btproxy-office"

        # Stored Factory Reset ID untouched
        loaded = await storage.async_load_device_data(TEST_MAC)
        assert loaded["factory_reset_id"] == 987654321

        # Legacy string sensors removed, new binary sensors created, energy sensor preserved
        assert ent_reg.async_get(relay_ent.entity_id) is None
        assert ent_reg.async_get(boost_ent.entity_id) is None
        assert ent_reg.async_get(energy_ent.entity_id) is not None
        assert (
            ent_reg.async_get_entity_id("binary_sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_heating")
            is not None
        )
        assert (
            ent_reg.async_get_entity_id("binary_sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_boost_active")
            is not None
        )
        assert (
            ent_reg.async_get_entity_id("binary_sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_problem")
            is not None
        )
        assert (
            ent_reg.async_get_entity_id("button", DOMAIN, "aa:bb:cc:dd:ee:ff_sync_clock")
            is not None
        )

        # Verify Diagnostics redacts secrets and serializes cleanly to JSON
        manager: EnstoThermostatManager = v1_entry.runtime_data
        manager.config_data["child_lock"] = {"enabled": True, "pin": 4321}
        diag = await async_get_config_entry_diagnostics(hass, v1_entry)
        serialized = json.dumps(diag)
        assert "4321" not in serialized
        assert "987654321" not in serialized
        assert diag["cached_configuration"]["child_lock"]["pin"] == "**REDACTED**"


async def test_bluetooth_discovery_flow_filters_non_pairing_and_pairs(
    hass: HomeAssistant,
) -> None:
    """Test Bluetooth auto-discovery ignores normal/OTA broadcasts and pairs when pairingState=1."""
    normal_info = MagicMock()
    normal_info.address = TEST_MAC
    normal_info.name = "Ensto"
    normal_info.manufacturer_data = {0x2806: b"ECO16BT;0;1;0;"}

    res_normal = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=normal_info
    )
    assert res_normal["type"] is FlowResultType.ABORT
    assert res_normal["reason"] == "not_in_pairing_mode"

    pairing_info = MagicMock()
    pairing_info.address = TEST_MAC
    pairing_info.name = "Ensto"
    pairing_info.manufacturer_data = {0x2806: b"EPHE5-BT;1;1;0;"}

    res_pair = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=pairing_info
    )
    assert res_pair["type"] is FlowResultType.FORM
    assert res_pair["step_id"] == "bluetooth_confirm"

    res_adapter = await hass.config_entries.flow.async_configure(
        res_pair["flow_id"], user_input={}
    )
    assert res_adapter["step_id"] == "adapter"

    res_currency = await hass.config_entries.flow.async_configure(
        res_pair["flow_id"], user_input={CONF_ADAPTER_SOURCE: "auto"}
    )
    assert res_currency["step_id"] == "currency"

    async def fake_connect(self, force: bool = False):
        self.model_number = "EPHE5-BT"
        self.device_name = "Living Room"

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_connect),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
        patch("custom_components.hass_ensto_ble.async_setup_entry", new=AsyncMock(return_value=True)),
    ):
        res_done = await hass.config_entries.flow.async_configure(
            res_pair["flow_id"],
            user_input={CONF_CURRENCY: 1, CONF_CONNECTION_MODE: CONNECTION_MODE_ON_DEMAND},
        )

    assert res_done["type"] is FlowResultType.CREATE_ENTRY
    assert res_done["title"] == "EPHE5-BT Living Room"
    assert res_done["data"][CONF_CONNECTION_MODE] == CONNECTION_MODE_ON_DEMAND


async def test_rejected_factory_reset_id_raises_config_entry_auth_failed(
    hass: HomeAssistant,
) -> None:
    """Test Section 5.3 lockout protection: rejected Reset ID raises ConfigEntryAuthFailed."""
    manager = EnstoThermostatManager(hass, TEST_MAC)
    await manager.storage_manager.async_save_device_data(TEST_MAC, 111222333)

    mock_client = MagicMock()
    mock_client.is_connected = True
    mock_client.pair = AsyncMock()
    mock_client.disconnect = AsyncMock()
    mock_client.write_gatt_char = AsyncMock(side_effect=BleakError("ATT Error 0x0E: Write Rejected"))

    with (
        patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch("homeassistant.components.bluetooth.async_scanner_devices_by_address", return_value=[]),
        patch("custom_components.hass_ensto_ble.ensto_thermostat_manager.establish_connection", AsyncMock(return_value=mock_client)),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await manager.connect()

    # Must NOT trigger exponential retry counter when auth fails
    assert manager._failed_connect_count == 0


async def test_response_actions_schedule_history_and_secondaries(
    hass: HomeAssistant,
    mock_ble_client: MagicMock,
) -> None:
    """Test v1.0.0 SupportsResponse actions for schedules, history, time sync, and secondaries."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="ELTE6-BT Primary",
        data={CONF_MAC_ADDRESS: TEST_MAC, CONF_ADAPTER_SOURCE: "auto", CONF_CURRENCY: 1},
        unique_id=TEST_MAC,
    )
    entry.add_to_hass(hass)

    sample_day = {
        "day": 1,
        "day_name": "Monday",
        "programs": [
            {
                "start_hour": 6,
                "start_minute": 0,
                "end_hour": 8,
                "end_minute": 0,
                "temp_offset": 2.0,
                "power_offset": 0,
                "enabled": True,
            }
        ],
    }

    async def fake_ensure_connection(self, force: bool = False):
        self.client = mock_ble_client
        self._authenticated = True
        self.model_number = "ELTE6-BT"
        self.device_name = "Hallway Primary"
        self.connected_at = None

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_ensure_connection),
        patch.object(EnstoThermostatManager, "read_software_revision", new=AsyncMock(return_value="1.14.0;3.2.3.0;0x01")),
        patch.object(EnstoThermostatManager, "read_hardware_revision", new=AsyncMock(return_value="1.0")),
        patch.object(EnstoThermostatManager, "read_manufacturing_date", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "_ble_read_split", new=AsyncMock(return_value=b"dummy")),
        patch.object(EnstoThermostatManager, "parse_real_time_indication", return_value={**SAMPLE_REAL_TIME_DATA, "floor_temperature": 0}),
        patch.object(EnstoThermostatManager, "async_refresh_config_cache", new=AsyncMock()),
        patch.object(EnstoThermostatManager, "read_date_and_time", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "read_energy_unit", new=AsyncMock(return_value={"currency_code": 1, "price": 0.12})),
        patch.object(EnstoThermostatManager, "read_calendar_day", new=AsyncMock(return_value=sample_day)),
        patch.object(
            EnstoThermostatManager,
            "read_weekly_schedule",
            new=AsyncMock(return_value={"name": "Home Eco", "days": {"monday": sample_day["programs"]}}),
        ),
        patch.object(EnstoThermostatManager, "write_weekly_schedule", new=AsyncMock(return_value=True)) as mock_write_sched,
        patch.object(
            EnstoThermostatManager,
            "read_secondary_devices",
            new=AsyncMock(
                return_value={
                    "role": "Primary",
                    "secondary_count": 1,
                    "max_secondaries": 10,
                    "secondaries": [{"index": 0, "address": "11:22:33:44:55:66", "name": "Window Heater", "fault": "No fault"}],
                }
            ),
        ),
        patch.object(EnstoThermostatManager, "sync_date_and_time", new=AsyncMock(return_value=True)) as mock_sync_clock,
        patch.object(EnstoThermostatManager, "read_daylight_saving", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        dev_reg = dr.async_get(hass)
        device = dev_reg.async_get_device(identifiers={(DOMAIN, TEST_MAC)})
        assert device is not None

        # 1. get_calendar_day returns structured response
        day_resp = await hass.services.async_call(
            DOMAIN,
            "get_calendar_day",
            {"device_id": device.id, "day": 1},
            blocking=True,
            return_response=True,
        )
        assert day_resp["day_name"] == "Monday"
        assert len(day_resp["programs"]) == 1

        # 2. get_weekly_schedule returns schedule name + days
        week_resp = await hass.services.async_call(
            DOMAIN,
            "get_weekly_schedule",
            {"device_id": device.id},
            blocking=True,
            return_response=True,
        )
        assert week_resp["name"] == "Home Eco"

        # 3. set_weekly_schedule validates and commits name + days
        await hass.services.async_call(
            DOMAIN,
            "set_weekly_schedule",
            {
                "device_id": device.id,
                "name": "Winter",
                "days": {"monday": sample_day["programs"]},
            },
            blocking=True,
        )
        mock_write_sched.assert_awaited_once()

        # 4. list_secondaries returns group info without reset_id
        sec_resp = await hass.services.async_call(
            DOMAIN,
            "list_secondaries",
            {"device_id": device.id},
            blocking=True,
            return_response=True,
        )
        assert sec_resp["role"] == "Primary"
        assert sec_resp["secondaries"][0]["name"] == "Window Heater"

        # 5. set_device_time syncs UTC clock
        await hass.services.async_call(
            DOMAIN,
            "set_device_time",
            {"device_id": device.id},
            blocking=True,
        )
        mock_sync_clock.assert_awaited_once()


async def test_reauth_flow_options_flow_on_demand_and_new_entities(
    hass: HomeAssistant,
    mock_ble_client: MagicMock,
) -> None:
    """Test reauth flow, options flow, on_demand session release, and v1.0.0 config entities."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="ECO16BT Study",
        data={
            CONF_MAC_ADDRESS: TEST_MAC,
            CONF_ADAPTER_SOURCE: "auto",
            CONF_CURRENCY: 1,
            CONF_CONNECTION_MODE: CONNECTION_MODE_ON_DEMAND,
        },
        options={
            CONF_ADAPTER_SOURCE: "auto",
            CONF_CURRENCY: 1,
            CONF_CONNECTION_MODE: CONNECTION_MODE_ON_DEMAND,
        },
        unique_id=TEST_MAC,
    )
    entry.add_to_hass(hass)

    storage = EnstoStorageManager(hass)
    await storage.async_save_device_data(TEST_MAC, 111)
    await storage.async_save_external_control_targets(TEST_MAC, {"flags_bt": 0x05, "abs_room_bt": 21.0})

    # 1. Reauth flow replaces old Reset ID while preserving external_control_bt targets
    reauth_init = await entry.start_reauth_flow(hass)
    assert reauth_init["type"] is FlowResultType.FORM
    assert reauth_init["step_id"] == "reauth_confirm"

    async def fake_reauth_connect(self, force: bool = False):
        await self.storage_manager.async_save_device_data(self.mac_address, 999888)

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_reauth_connect),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)),
    ):
        reauth_done = await hass.config_entries.flow.async_configure(
            reauth_init["flow_id"], user_input={}
        )
    assert reauth_done["type"] is FlowResultType.ABORT
    assert reauth_done["reason"] == "reauth_successful"
    reloaded_record = await storage.async_load_device_data(TEST_MAC)
    assert reloaded_record["factory_reset_id"] == 999888
    assert reloaded_record["external_control_bt"]["abs_room_bt"] == 21.0

    # 2. Options flow updates currency and connection mode
    opt_init = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt_init["type"] is FlowResultType.FORM
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)):
        opt_done = await hass.config_entries.options.async_configure(
            opt_init["flow_id"],
            user_input={
                CONF_ADAPTER_SOURCE: "auto",
                CONF_CURRENCY: 2,
                CONF_CONNECTION_MODE: CONNECTION_MODE_ON_DEMAND,
            },
        )
    assert opt_done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_CURRENCY] == 2

    # 3. On-demand coordinator disconnects session after polling, and v1.0.0 entities write proper bytes
    disconnect_calls = 0

    async def fake_connect_on_demand(self, force: bool = False):
        self.client = mock_ble_client
        self._authenticated = True
        self._has_connected_once = True
        self.model_number = "ECO16BT"
        self.device_name = "Study"
        self.connected_at = None

    async def track_disconnect(self):
        nonlocal disconnect_calls
        disconnect_calls += 1

    written_gatt: dict[str, bytes] = {}

    async def record_write(self, uuid: str, data: bytes | bytearray, label: str = "") -> bool:
        written_gatt[uuid] = bytes(data)
        return True

    with (
        patch("homeassistant.components.bluetooth.async_get_scanner", return_value=MagicMock()),
        patch.object(EnstoThermostatManager, "ensure_connection", new=fake_connect_on_demand),
        patch.object(EnstoThermostatManager, "disconnect_session", new=track_disconnect),
        patch.object(EnstoThermostatManager, "read_software_revision", new=AsyncMock(return_value="1.14.0;3.2.3.0;0x01")),
        patch.object(EnstoThermostatManager, "read_hardware_revision", new=AsyncMock(return_value="1.3")),
        patch.object(EnstoThermostatManager, "read_manufacturing_date", new=AsyncMock(return_value="2025-06-01")),
        patch.object(EnstoThermostatManager, "_ble_read_split", new=AsyncMock(return_value=b"dummy")),
        patch.object(EnstoThermostatManager, "parse_real_time_indication", return_value=dict(SAMPLE_REAL_TIME_DATA)),
        patch.object(EnstoThermostatManager, "async_refresh_config_cache", new=AsyncMock()),
        patch.object(EnstoThermostatManager, "restore_bt_external_control_if_reset", new=AsyncMock(return_value=False)),
        patch.object(EnstoThermostatManager, "read_date_and_time", new=AsyncMock(return_value=None)),
        patch.object(EnstoThermostatManager, "read_energy_unit", new=AsyncMock(return_value={"currency_code": 2, "price": 0.95})),
        patch.object(EnstoThermostatManager, "_ble_write", new=record_write),
        patch.object(EnstoThermostatManager, "cleanup", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # On-demand mode disconnected after initial refresh
        assert disconnect_calls >= 1

        ent_reg = er.async_get(hass)
        manager: EnstoThermostatManager = entry.runtime_data
        manager.config_data["child_lock"] = {"enabled": False, "pin": 4321}
        manager.config_data["led_brightness"] = {"red": 50, "green": 50, "blue": 50}

        # Floor area 12.5 m² writes raw uint16 125 (0x7D 0x00)
        area_id = ent_reg.async_get_entity_id("number", DOMAIN, "aa:bb:cc:dd:ee:ff_floor_area")
        await hass.services.async_call(
            "number", "set_value", {"entity_id": area_id, "value": 12.5}, blocking=True
        )
        from custom_components.hass_ensto_ble.const import (
            CHILD_LOCK_UUID,
            FLOOR_AREA_UUID,
            LED_BRIGHTNESS_UUID,
            POWER_CONTROL_CYCLE_UUID,
        )

        assert int.from_bytes(written_gatt[FLOOR_AREA_UUID], "little") == 125

        # Power control cycle writes 1 byte
        cycle_id = ent_reg.async_get_entity_id(
            "number", DOMAIN, "aa:bb:cc:dd:ee:ff_power_control_cycle"
        )
        await hass.services.async_call(
            "number", "set_value", {"entity_id": cycle_id, "value": 60}, blocking=True
        )
        assert written_gatt[POWER_CONTROL_CYCLE_UUID] == bytes([60])

        # LED brightness blue=10 preserves red=50, green=50
        led_blue_id = ent_reg.async_get_entity_id(
            "number", DOMAIN, "aa:bb:cc:dd:ee:ff_led_brightness_blue"
        )
        await hass.services.async_call(
            "number", "set_value", {"entity_id": led_blue_id, "value": 10}, blocking=True
        )
        assert written_gatt[LED_BRIGHTNESS_UUID] == bytes([50, 50, 10])

        # Child lock turn_on preserves stored PIN 4321
        lock_id = ent_reg.async_get_entity_id(
            "switch", DOMAIN, "aa:bb:cc:dd:ee:ff_child_lock_switch"
        )
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": lock_id}, blocking=True
        )
        assert written_gatt[CHILD_LOCK_UUID] == bytes([1]) + (4321).to_bytes(2, "little")


def test_adapter_failover_deprioritizes_unbonded_adapter_and_remembers_good_bond(
    hass: HomeAssistant,
) -> None:
    """Test multi-adapter environments rotate past unbonded adapters and honor pinned proxies."""
    manager = EnstoThermostatManager(hass, TEST_MAC)
    manager.adapter_source = "auto"

    dev_hci0 = MagicMock()
    dev_hci0.scanner.source = "0A:62:30:31:7A:25"
    dev_hci0.ble_device = MagicMock(name="hci0_ble")
    dev_hci0.ble_device.details = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"}
    dev_hci0.advertisement.rssi = -78

    dev_proxy = MagicMock()
    dev_proxy.scanner.source = "30:ED:A0:65:B6:F2"
    dev_proxy.ble_device = MagicMock(name="proxy_ble")
    dev_proxy.ble_device.details = {"source": "30:ED:A0:65:B6:F2"}
    dev_proxy.advertisement.rssi = -88

    with patch(
        "homeassistant.components.bluetooth.async_scanner_devices_by_address",
        return_value=[dev_hci0, dev_proxy],
    ):
        # First attempt in auto mode picks stronger RSSI (-78 dBm hci0)
        first = manager._select_ble_device()
        assert first is dev_hci0.ble_device

        # Simulate AuthenticationFailed on unbonded hci0, then ConfigEntryNotReady creating a new manager
        manager._failed_adapters["0A:62:30:31:7A:25"] = 1e18
        retry_manager = EnstoThermostatManager(hass, TEST_MAC)
        retry_manager.adapter_source = "auto"
        second = retry_manager._select_ble_device()
        assert second is dev_proxy.ble_device

        # Once proxy authenticates, even after hci0 cooldown expires, bonded proxy is preferred across reloads
        retry_manager._last_good_adapter_source = "30:ED:A0:65:B6:F2"
        retry_manager._adapter_cache["last_good"] = "30:ED:A0:65:B6:F2"
        retry_manager._failed_adapters.clear()
        reload_manager = EnstoThermostatManager(hass, TEST_MAC)
        reload_manager.adapter_source = "auto"
        third = reload_manager._select_ble_device()
        assert third is dev_proxy.ble_device

    # Strictly pinned adapter must NOT grab ACL via hci0 when only hci0 sees the first advertisement
    pinned_manager = EnstoThermostatManager(hass, TEST_MAC)
    pinned_manager.adapter_source = "30:ED:A0:65:B6:F2"
    with patch(
        "homeassistant.components.bluetooth.async_scanner_devices_by_address",
        return_value=[dev_hci0],
    ):
        assert pinned_manager._select_ble_device() is None


