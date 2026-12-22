"""Client for the public map of the Austrian radiation early warning system.

A source of its own next to the Umweltbundesamt air quality map: another
operator, other stations, other numbers. One request answers for all of its
stations at once, so there is nothing to plan or to group here - every entry
reads its station out of the same answer.

The values are hourly means of the ambient gamma dose rate in nSv/h, published
automatically and unchecked. Like the air quality map this is an undocumented
interface and may change without notice.

**Coordinates.** The interface places a station by its pixel position on the
map image, not by latitude and longitude. The map turns out to be a plain
projection, so the position can be calculated back, see :func:`pixel_to_wgs84`.
The result is an approximation and is marked as such on the entity.

No Home Assistant imports, so this can be exercised on its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from .api import AustrianAirQualityConnectionError
from .const import AT_BBOX

_LOGGER = logging.getLogger(__name__)

RADIATION_URL = "https://mb.strahlenschutz.gv.at/api/current"
REQUEST_TIMEOUT = 30

# The source publishes a new mean every hour. Beyond this age it has stopped
# doing so, and its last value must not pass for the current one any longer.
MAX_READING_AGE = timedelta(hours=3)

# Pixel position to WGS84, as the coefficients of 1, u, v, u*u, u*v, v*v with
# u = (x - 350) / 300 and v = (y - 190) / 300. Fitted by least squares on
# 2026-12-22 against the GeoNames town centres of 91 of the 111 stations.
# Leaving each station out in turn, its position came out 0.9 km (median) and
# at most 4 km away from the town centre - which is itself not where the probe
# stands, so this is the accuracy to expect, not a guarantee.
_LONGITUDE = (13.4323954, 3.3791514, -0.0114414, -0.0068228, -0.1375899, 0.0215012)
_LATITUDE = (47.5956009, -0.0040535, -2.3234232, -0.0557500, 0.0041745, 0.0130335)


@dataclass(slots=True, frozen=True)
class RadiationStation:
    """A probe of the early warning system and its current value."""

    station_id: str
    name: str
    # None while the source shows the station without a current value.
    value: float | None
    measured_at: datetime | None
    latitude: float | None
    longitude: float | None

    def is_current(self, now: datetime) -> bool:
        """Whether there is a value, and one recent enough to be shown.

        Without a timestamp the age is unknown rather than too high, so the
        value stays.
        """
        if self.value is None:
            return False
        return self.measured_at is None or now - self.measured_at <= MAX_READING_AGE


def _number(raw: object) -> float | None:
    """A JSON number as float; bool is an int to Python but not a reading."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def pixel_to_wgs84(x: float, y: float) -> tuple[float, float] | None:
    """Approximate (latitude, longitude) of a position on the map image.

    Anything that lands outside Austria yields None: it would mean that the
    image behind the numbers has changed, and no position is better than a
    wrong one.
    """
    u = (x - 350) / 300
    v = (y - 190) / 300
    terms = (1.0, u, v, u * u, u * v, v * v)
    latitude = sum(c * t for c, t in zip(_LATITUDE, terms))
    longitude = sum(c * t for c, t in zip(_LONGITUDE, terms))
    lat_start, lat_end, lng_start, lng_end = AT_BBOX
    if not (lat_start <= latitude <= lat_end and lng_start <= longitude <= lng_end):
        return None
    return round(latitude, 3), round(longitude, 3)


def parse_stations(payload: Any) -> dict[str, RadiationStation]:
    """All stations of an answer, by station number.

    Raises when the answer does not have the known shape. A single malformed
    station is skipped instead, so it cannot take the others down.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise AustrianAirQualityConnectionError(
            "Unexpected response from the radiation early warning system"
        )

    # One timestamp for the whole answer, as POSIX seconds.
    timestamp = _number(payload.get("time"))
    measured_at = None
    if timestamp is not None:
        try:
            measured_at = datetime.fromtimestamp(timestamp, UTC)
        except (ValueError, OverflowError, OSError):
            _LOGGER.debug("Unknown time format: %s", timestamp)

    stations: dict[str, RadiationStation] = {}
    for item in payload["data"]:
        if not isinstance(item, dict) or not item.get("nummer"):
            continue
        station_id = str(item["nummer"])
        value = _number(item.get("messwert"))
        if value is not None and value <= 0:
            # There is natural background radiation everywhere, so this can
            # only be a placeholder for a missing value.
            value = None
        x, y = _number(item.get("koordinatenX")), _number(item.get("koordinatenY"))
        position = pixel_to_wgs84(x, y) if x is not None and y is not None else None
        stations[station_id] = RadiationStation(
            station_id=station_id,
            name=str(item.get("name") or station_id),
            value=value,
            measured_at=measured_at,
            latitude=position[0] if position else None,
            longitude=position[1] if position else None,
        )
    return stations


async def async_fetch_stations(
    session: aiohttp.ClientSession,
) -> dict[str, RadiationStation]:
    """Fetch the current value of every station, in a single request."""
    try:
        async with session.get(
            RADIATION_URL, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        ) as response:
            if response.status != 200:
                raise AustrianAirQualityConnectionError(f"HTTP {response.status}")
            text = await response.text()
    except asyncio.TimeoutError as err:
        raise AustrianAirQualityConnectionError("Timeout") from err
    except aiohttp.ClientError as err:
        raise AustrianAirQualityConnectionError(f"Connection error: {err}") from err

    try:
        payload = json.loads(text)
    except ValueError as err:
        raise AustrianAirQualityConnectionError("Response is not valid JSON") from err
    return parse_stations(payload)
