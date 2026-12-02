"""Tests that coordinator updates and entity actions do not overlap."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant

from custom_components.hass_ensto_ble.data_coordinator import EnstoDataUpdateCoordinator
from custom_components.hass_ensto_ble.select import EnstoHeatingModeSelect


async def test_action_waits_for_in_progress_update(hass: HomeAssistant) -> None:
    """An action waits for an in-progress _read_data() before writing."""
    manager = MagicMock()
    manager.mac_address = "AA:BB:CC:DD:EE:FF"
    manager.device_name = "First"
    manager.model_number = "ECO16BT"
    manager.connected_at = 0.0  # already settled
    manager.config_data = {}
    manager.ensure_connection = AsyncMock()
    manager.async_refresh_config_cache = AsyncMock()
    manager.read_date_and_time = AsyncMock(return_value=None)
    manager.read_daylight_saving = AsyncMock(return_value=None)

    read_started = asyncio.Event()
    release_read = asyncio.Event()
    events: list[str] = []

    async def slow_read(*_args):
        events.append("read_start")
        read_started.set()
        await release_read.wait()
        events.append("read_end")
        return b"realtime"

    async def write_mode(mode_number: int) -> bool:
        events.append(f"write_{mode_number}")
        return True

    manager._ble_read_split = AsyncMock(side_effect=slow_read)
    manager.parse_real_time_indication.return_value = {"heating_mode": "Room"}
    manager.write_heating_mode = AsyncMock(side_effect=write_mode)

    coordinator = EnstoDataUpdateCoordinator(hass, manager)
    coordinator.data = {"heating_mode": "Room"}
    coordinator.async_request_refresh = AsyncMock()

    select = EnstoHeatingModeSelect(coordinator, manager)
    select.async_write_ha_state = MagicMock()

    update_task = asyncio.create_task(coordinator._async_update_data())
    await read_started.wait()

    action_task = asyncio.create_task(select.async_select_option("Power"))
    await asyncio.sleep(0)
    assert events == ["read_start"]

    release_read.set()
    await asyncio.gather(update_task, action_task)

    assert events == ["read_start", "read_end", "write_4"]
    assert coordinator.data["heating_mode"] == "Power"
    coordinator.async_request_refresh.assert_awaited_once()


async def test_action_does_not_wait_for_connecting(hass: HomeAssistant) -> None:
    """Connecting stays outside coordinator.lock so actions aren't blocked by reconnects."""
    manager = MagicMock()
    manager.mac_address = "AA:BB:CC:DD:EE:FF"
    manager.device_name = "First"
    manager.model_number = "ECO16BT"
    manager.connected_at = None
    manager.config_data = {}
    manager.async_refresh_config_cache = AsyncMock()
    manager.read_date_and_time = AsyncMock(return_value=None)
    manager.read_daylight_saving = AsyncMock(return_value=None)

    connecting = asyncio.Event()
    release_connect = asyncio.Event()

    async def slow_connect():
        connecting.set()
        await release_connect.wait()

    manager.ensure_connection = AsyncMock(side_effect=slow_connect)
    manager._ble_read_split = AsyncMock(return_value=b"realtime")
    manager.parse_real_time_indication.return_value = {"heating_mode": "Room"}
    manager.write_heating_mode = AsyncMock(return_value=True)

    coordinator = EnstoDataUpdateCoordinator(hass, manager)
    coordinator.data = {"heating_mode": "Room"}
    coordinator.async_request_refresh = AsyncMock()

    select = EnstoHeatingModeSelect(coordinator, manager)
    select.async_write_ha_state = MagicMock()

    update_task = asyncio.create_task(coordinator._async_update_data())
    await connecting.wait()

    # Action should complete immediately without waiting for slow_connect
    await select.async_select_option("Power")
    assert coordinator.data["heating_mode"] == "Power"

    release_connect.set()
    await update_task
