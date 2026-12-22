"""The one fetch behind every radiation station of this installation.

Separate from the air quality hub on purpose: that one exists to bundle many
requests into few, while here a single request already answers for all stations.
A plain coordinator shared by all radiation entries is all it takes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AustrianAirQualityApiError
from .const import DATA_RADIATION, DEFAULT_SCAN_INTERVAL, DOMAIN
from .radiation import RadiationStation, async_fetch_stations

_LOGGER = logging.getLogger(__name__)

type RadiationConfigEntry = ConfigEntry["RadiationCoordinator"]


class RadiationCoordinator(DataUpdateCoordinator[dict[str, RadiationStation]]):
    """All stations of the radiation early warning system.

    Polls only while an entity listens, so it goes quiet by itself once the
    last radiation entry is gone.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize coordinator, bound to no entry because all share it."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name=f"{DOMAIN}_radiation",
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self._lock = asyncio.Lock()
        self._fetched_at: datetime | None = None

    async def async_ensure_data(self) -> None:
        """Have current data, fetching only if a sibling has not just done so.

        A failed refresh leaves the time of the last good one in place, so the
        failure has to be looked at as well. Otherwise a station set up right
        after it would be turned away until that time runs out, without the
        source ever being asked again.
        """
        async with self._lock:
            if (
                not self.last_update_success
                or self._fetched_at is None
                or dt_util.utcnow() - self._fetched_at >= DEFAULT_SCAN_INTERVAL
            ):
                await self.async_refresh()
        if not self.last_update_success:
            raise ConfigEntryNotReady(
                f"Failed to retrieve radiation data: {self.last_exception}"
            )

    async def _async_update_data(self) -> dict[str, RadiationStation]:
        """Fetch all stations."""
        try:
            stations = await async_fetch_stations(async_get_clientsession(self.hass))
        except AustrianAirQualityApiError as err:
            raise UpdateFailed(f"Failed to retrieve radiation data: {err}") from err
        self._fetched_at = dt_util.utcnow()
        return stations


@callback
def async_get_radiation_coordinator(hass: HomeAssistant) -> RadiationCoordinator:
    """The shared coordinator of this installation, created on first use."""
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_RADIATION not in data:
        data[DATA_RADIATION] = RadiationCoordinator(hass)
    return data[DATA_RADIATION]
