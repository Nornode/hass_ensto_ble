"""Unit tests for GATT serialization, CRC-6 framing, and split read/write deadlock prevention."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

import tests.mocks  # noqa: F401

from custom_components.hass_ensto_ble.ensto_thermostat_manager import EnstoThermostatManager
from custom_components.hass_ensto_ble.protocol import crc6, segment_payload


class TestGattSerialization(unittest.IsolatedAsyncioTestCase):
    """Test GATT lock serialization and CRC-6 segmented read/write behavior."""

    async def asyncSetUp(self):
        self.hass = MagicMock()
        self.manager = EnstoThermostatManager(self.hass, "AA:BB:CC:DD:EE:FF")
        self.mock_client = MagicMock()
        self.mock_client.is_connected = True
        self.mock_client.mtu_size = 23
        self.mock_client.read_gatt_char = AsyncMock()
        self.mock_client.write_gatt_char = AsyncMock()
        self.manager.client = self.mock_client
        self.manager._authenticated = True

    async def test_single_read_acquires_lock(self):
        """Test single GATT read executes and releases the lock."""
        self.mock_client.read_gatt_char.return_value = b"\x01\x02"
        self.assertFalse(self.manager._gatt_lock.locked())
        result = await self.manager._ble_read("dummy-uuid", "test")
        self.assertEqual(result, b"\x01\x02")
        self.assertFalse(self.manager._gatt_lock.locked())

    async def test_single_write_acquires_lock(self):
        """Test single GATT write executes and releases the lock."""
        self.mock_client.write_gatt_char.return_value = None
        self.assertFalse(self.manager._gatt_lock.locked())
        success = await self.manager._ble_write("dummy-uuid", b"\x01", "test")
        self.assertTrue(success)
        self.assertFalse(self.manager._gatt_lock.locked())

    async def test_split_read_does_not_deadlock_and_preserves_trailing_zeros(self):
        """Test segmented read verifies CRC-6, preserves trailing zeros, and does not deadlock."""
        payload = b"abcdef\x00\x00"
        end_header = 0x40 | crc6(payload)
        self.mock_client.read_gatt_char.side_effect = [
            b"\x80abc",
            bytes([end_header]) + b"def\x00\x00",
        ]

        result = await asyncio.wait_for(
            self.manager._ble_read_split("dummy-uuid", "split test"),
            timeout=2.0,
        )
        self.assertEqual(result, payload)
        self.assertFalse(self.manager._gatt_lock.locked())

    async def test_split_read_retries_once_on_bad_crc(self):
        """Test segmented read automatically retries once when CRC-6 mismatches."""
        payload = b"123456789"
        good_segments = segment_payload(payload, mtu=247)
        bad_segment = bytes([0xC0 | ((crc6(payload) ^ 0x01) & 0x3F)]) + payload
        self.mock_client.read_gatt_char.side_effect = [bad_segment, *good_segments]

        result = await self.manager._ble_read_split("dummy-uuid", "crc retry test")
        self.assertEqual(result, payload)
        self.assertEqual(self.mock_client.read_gatt_char.call_count, 2)

    async def test_split_write_does_not_deadlock_and_uses_mtu_chunks(self):
        """Test segmented write chunks by MTU-4 with CRC-6 without deadlocking."""
        # At MTU=23, max fragment size is 19 bytes -> 30-byte payload takes 2 segments
        payload = bytes(range(30))
        success = await asyncio.wait_for(
            self.manager._ble_write_split("dummy-uuid", payload, "split write test"),
            timeout=2.0,
        )
        self.assertTrue(success)
        self.assertEqual(self.mock_client.write_gatt_char.call_count, 2)
        first_pkt = self.mock_client.write_gatt_char.call_args_list[0].args[1]
        second_pkt = self.mock_client.write_gatt_char.call_args_list[1].args[1]
        self.assertEqual(first_pkt[0], 0x80)
        self.assertEqual(second_pkt[0], 0x40 | crc6(payload))
        self.assertEqual(first_pkt[1:] + second_pkt[1:], payload)
        self.assertFalse(self.manager._gatt_lock.locked())

    async def test_concurrent_reads_serialize(self):
        """Test that concurrent _ble_read calls serialize properly."""
        execution_order = []

        async def slow_read(uuid):
            execution_order.append(f"start_{uuid}")
            await asyncio.sleep(0.05)
            execution_order.append(f"end_{uuid}")
            return b"ok"

        self.mock_client.read_gatt_char.side_effect = slow_read

        task1 = asyncio.create_task(self.manager._ble_read("uuid1", "read 1"))
        task2 = asyncio.create_task(self.manager._ble_read("uuid2", "read 2"))

        await asyncio.gather(task1, task2)

        self.assertEqual(len(execution_order), 4)
        self.assertEqual(execution_order[0][:5], "start")
        self.assertEqual(execution_order[1][:3], "end")
        self.assertEqual(execution_order[2][:5], "start")
        self.assertEqual(execution_order[3][:3], "end")
        self.assertEqual(execution_order[0][6:], execution_order[1][4:])
        self.assertEqual(execution_order[2][6:], execution_order[3][4:])


if __name__ == "__main__":
    unittest.main()
