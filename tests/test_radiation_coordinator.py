"""Unit tests for the fetch shared by all radiation stations.

Runs on the Home Assistant stand-in of ``test_hub``, extended by the two names
only this coordinator needs. The same limits apply: entry setup and the entity
itself belong in the test instance.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from datetime import timedelta
from unittest import mock

import test_hub

_exceptions = sys.modules["homeassistant.exceptions"]
if not hasattr(_exceptions, "ConfigEntryNotReady"):

    class _ConfigEntryNotReady(Exception):
        """Home Assistant's "try again later" signal."""

    _exceptions.ConfigEntryNotReady = _ConfigEntryNotReady  # type: ignore[attr-defined]

if "homeassistant.helpers.aiohttp_client" not in sys.modules:
    _aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    _aiohttp_client.async_get_clientsession = lambda hass: None  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.aiohttp_client"] = _aiohttp_client

ConfigEntryNotReady = _exceptions.ConfigEntryNotReady
module = importlib.import_module(f"{test_hub._PACKAGE}.radiation_coordinator")


class TestEnsureData(unittest.IsolatedAsyncioTestCase):
    """When setting up a station asks the source, and when it does not."""

    def setUp(self) -> None:
        self.fetch = mock.AsyncMock(return_value={})
        patcher = mock.patch.object(module, "async_fetch_stations", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.coordinator = module.RadiationCoordinator(test_hub.HomeAssistant())

    def _fail(self) -> None:
        self.fetch.side_effect = test_hub.api.AustrianAirQualityConnectionError("down")

    async def test_a_second_station_shares_the_first_fetch(self) -> None:
        await self.coordinator.async_ensure_data()
        await self.coordinator.async_ensure_data()
        self.assertEqual(self.fetch.await_count, 1)

    async def test_old_data_is_fetched_again(self) -> None:
        await self.coordinator.async_ensure_data()
        self.coordinator._fetched_at -= timedelta(hours=1)
        await self.coordinator.async_ensure_data()
        self.assertEqual(self.fetch.await_count, 2)

    async def test_a_source_that_is_down_is_reported(self) -> None:
        self._fail()
        with self.assertRaises(ConfigEntryNotReady):
            await self.coordinator.async_ensure_data()

    async def test_a_failed_refresh_does_not_block_the_next_station(self) -> None:
        await self.coordinator.async_ensure_data()
        self._fail()
        await self.coordinator.async_refresh()
        self.fetch.side_effect = None
        await self.coordinator.async_ensure_data()
        self.assertTrue(self.coordinator.last_update_success)
        self.assertEqual(self.fetch.await_count, 3)


if __name__ == "__main__":
    unittest.main()
