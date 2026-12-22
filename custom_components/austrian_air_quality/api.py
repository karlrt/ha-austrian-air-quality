"""Client for the JSON interface of the Umweltbundesamt air quality map.

Note: This is an undocumented interface used by the public map application
at luft.umweltbundesamt.at. It may change without notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt

import aiohttp

from .const import (
    AT_BBOX,
    MEANTYPE_CURRENT,
    MEANTYPE_DAILY,
    MEANTYPES,
    POLLUTANT_CO,
    POLLUTANT_NO,
    POLLUTANT_NO2,
    POLLUTANT_O3,
    POLLUTANT_PM10,
    POLLUTANT_PM25,
    POLLUTANT_SO2,
    STATION_BBOX_PADDING,
    measurement_key,
)

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://luft.umweltbundesamt.at/pub/map_chart/index.pl"
REQUEST_TIMEOUT = 30

# The endpoint is public and undocumented, so the pollutant queries are spaced
# out by this many seconds.
REQUEST_DELAY = 0.3

# How long to wait before asking again for what failed, in seconds.
RETRY_DELAY = 3.0

# How many queries the setup dialog keeps open at a time, because somebody is
# waiting for it. The source works on about two at once: measured on 2026-12-22
# with the whole of Austria, three or seven took just as long. The regular
# updates have time and stay with one after the other.
SEARCH_PARALLEL = 2

EARTH_RADIUS_KM = 6371.0

# The interface currently answers in English. The German abbreviations that
# differ from it are accepted as well, so a locale switch at the source would
# not silently drop the timestamp. "Jän" is the Austrian form of January.
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    )
}
_MONTHS.update({"Jän": 1, "Mär": 3, "Mai": 5, "Okt": 10, "Dez": 12})

# The source documents its times as CET, all year round. Without an offset in
# the timestamp that is the assumption to make; reading such a value as UTC
# would shift every timestamp by an hour without anything looking wrong.
CET = timezone(timedelta(hours=1))

# The missing offset would be a change at the source, not a per-value quirk, so
# it is worth a warning - but only the first one.
_missing_offset_warned = False

_TIME_RE = re.compile(
    r"^(\d{1,2})\s+(\w{3})\s+(\d{4})\s+"
    r"(\d{2}):(\d{2}):(\d{2})\s*(?:GMT)?\s*([+-]\d{4})?$"
)


class AustrianAirQualityApiError(Exception):
    """Error retrieving air quality data."""


class AustrianAirQualityConnectionError(AustrianAirQualityApiError):
    """Network error or unexpected response."""


def parse_measurement_time(raw: str | None) -> datetime | None:
    """Robustly parse the interface timestamp, without relying on the locale.

    Example value: "28 Aug 2026 13:30:00 GMT+0100". English and German month
    abbreviations are both understood; anything else yields None.

    Warning: The source provides times in CET according to country documentation,
    also during daylight saving time. The offset is used as provided, and CET is
    assumed where the timestamp carries none.
    """
    global _missing_offset_warned

    if not raw:
        return None
    match = _TIME_RE.match(raw.strip())
    if not match:
        _LOGGER.debug("Unknown time format: %s", raw)
        return None
    day, month, year, hour, minute, second, offset = match.groups()
    if month not in _MONTHS:
        _LOGGER.debug("Unknown month abbreviation: %s", raw)
        return None
    if offset:
        sign = 1 if offset[0] == "+" else -1
        tzinfo = timezone(
            sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[3:5]))
        )
    else:
        tzinfo = CET
        if not _missing_offset_warned:
            _missing_offset_warned = True
            _LOGGER.warning(
                "Timestamp %s carries no time zone offset; reading it as CET "
                "(UTC+1), the convention documented for this source",
                raw,
            )
    try:
        return datetime(
            int(year),
            _MONTHS[month],
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=tzinfo,
        )
    except ValueError:
        return None


def match_rank(query: str, name: str, address: str = "") -> int | None:
    """How well a station fits a search term, 0 being best, None not at all.

    The name counts before the address, otherwise a "Klagenfurter Straße" in
    another town outranks the stations actually called Klagenfurt. Within each
    of the two, the start of a word counts before the middle of one: "Linz" is
    meant to find Linz before Glinzendorf.
    """
    term = re.escape(query.strip().casefold())
    for rank, text in enumerate((name.casefold(), address.casefold())):
        if re.search(rf"(?<!\w){term}", text):
            return 2 * rank
        if re.search(term, text):
            return 2 * rank + 1
    return None


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points in kilometres."""
    d_lat = radians(lat2 - lat1)
    d_lon = radians(lon2 - lon1)
    a = (
        sin(d_lat / 2) ** 2
        + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * asin(sqrt(a))


@dataclass(slots=True)
class AustrianAirQualityMeasurement:
    """A measurement from a station."""

    station_id: str
    station_name: str
    location: str | None
    owner: str | None
    value: float
    unit: str
    measured_at: datetime | None
    measured_at_raw: str | None
    value_class: str | None
    latitude: float | None
    longitude: float | None
    altitude: float | None


@dataclass(slots=True)
class AustrianAirQualityStation:
    """A measurement station with all available measurement types."""

    station_id: str
    station_name: str
    location: str | None
    owner: str | None
    latitude: float | None
    longitude: float | None
    altitude: float | None = None
    # Key: measurement key, i.e. pollutant plus averaging period
    # (pm10, pm10_daily, no2, no2_daily, ...) as built by measurement_key().
    # Value: AustrianAirQualityMeasurement
    measurements: dict[str, AustrianAirQualityMeasurement] = field(
        default_factory=dict
    )

    @property
    def pollutants(self) -> list[str]:
        """Pollutant keys this station currently reports, in a stable order.

        Based on the freshest averaging period, which is what the config flow
        shows while the station is being picked.
        """
        return [
            pollutant
            for pollutant in _COMPONENTS
            if measurement_key(pollutant, MEANTYPE_CURRENT) in self.measurements
        ]


@dataclass(slots=True)
class AustrianAirQualityAnswer:
    """What came back for a query plan.

    A measurement that is missing from the stations can mean two things: the
    source has none, or the request for it failed. ``failed`` tells the two
    apart. It holds the measurement keys of the failed requests and the reason.
    """

    stations: dict[str, AustrianAirQualityStation] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


def _to_float(raw: object) -> float | None:
    """Convert a value (with comma or decimal point) to float."""
    if raw is None:
        return None
    try:
        return float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _parse_measurement(entry: dict) -> AustrianAirQualityMeasurement | None:
    """Parse a single measurement from the API response."""
    station_id = entry.get("stationid")
    value = _to_float(entry.get("value"))
    if not station_id or value is None:
        return None

    meta = entry.get("MetaInfo") or {}
    coords = ((entry.get("gml$Point") or {}).get("gml$coord")) or {}
    raw_time = entry.get("time")

    return AustrianAirQualityMeasurement(
        station_id=str(station_id),
        station_name=str(meta.get("Name") or station_id),
        location=meta.get("Location"),
        owner=meta.get("Owner"),
        value=value,
        unit=str(entry.get("unit") or ""),
        measured_at=parse_measurement_time(raw_time),
        measured_at_raw=raw_time,
        # The interface provides longitude under X and latitude under Y,
        # despite the EPSG:31287 label.
        latitude=_to_float(coords.get("Y")),
        longitude=_to_float(coords.get("X")),
        altitude=_to_float(coords.get("Z")),
        value_class=entry.get("valueclass"),
    )


# API component name of every pollutant. "_K" marks the continuously measuring
# instruments, which are the only ones the map interface serves.
_COMPONENTS: dict[str, str] = {
    POLLUTANT_PM10: "PM10_K",
    POLLUTANT_PM25: "PM2_5_K",
    POLLUTANT_NO2: "NO2",
    POLLUTANT_NO: "NO",
    POLLUTANT_O3: "O3",
    POLLUTANT_SO2: "SO2",
    POLLUTANT_CO: "CO",
}

# API averaging period of every meantype key. The interface also knows MW1,
# MW3, MW8 and MW24 for all of these components; only the two below are
# fetched, to keep the number of requests per update reasonable.
_API_MEANTYPES: dict[str, str] = {
    MEANTYPE_CURRENT: "HMW",
    MEANTYPE_DAILY: "TMW",
}


# Every pollutant in every averaging period: what a station is fetched with
# unless its entry asks for less.
ALL_QUERIES: tuple[tuple[str, str], ...] = tuple(
    (pollutant, meantype) for pollutant in _COMPONENTS for meantype in MEANTYPES
)

# What the station search needs: the freshest value of every pollutant, enough
# to show what a station measures.
SEARCH_QUERIES: tuple[tuple[str, str], ...] = tuple(
    (pollutant, MEANTYPE_CURRENT) for pollutant in _COMPONENTS
)


def _queries(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """Query plan as (measurement key, API component, API averaging period).

    Pairs this client cannot serve are skipped rather than raising: the plan
    comes from stored options, which outlive any renaming here.
    """
    return [
        (
            measurement_key(pollutant, meantype),
            _COMPONENTS[pollutant],
            _API_MEANTYPES[meantype],
        )
        for pollutant, meantype in pairs
        if pollutant in _COMPONENTS and meantype in _API_MEANTYPES
    ]


class AustrianAirQualityApi:
    """Encapsulates HTTP calls to the map application."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        """Initialize client with a shared aiohttp session."""
        self._session = session

    async def async_get_stations(
        self, bbox: tuple[float, float, float, float] | None = None
    ) -> list[AustrianAirQualityStation]:
        """Fetch the currently reporting measurement stations in a bounding box.

        Queries every known pollutant and aggregates them per station, so each
        returned station already carries the measurements it currently reports.
        Defaults to all of Austria. Used by the config flow to populate the
        station picker and to show what a station actually measures.

        Only the freshest averaging period is requested here: the picker just
        needs to know what a station measures, and the search may cover all of
        Austria, where every additional averaging period means another large
        response.
        """
        answer = await self._async_collect(
            bbox or AT_BBOX, queries=SEARCH_QUERIES, parallel=SEARCH_PARALLEL
        )
        return sorted(
            answer.stations.values(), key=lambda station: station.station_name
        )

    async def async_fetch_station_data(
        self,
        station_id: str,
        latitude: float | None = None,
        longitude: float | None = None,
        queries: Sequence[tuple[str, str]] | None = None,
    ) -> AustrianAirQualityStation | None:
        """Fetch measurements for a single measurement station.

        ``queries`` is the plan as (pollutant, averaging period) pairs, so an
        entry only pays for what it actually tracks. Left out, every pollutant
        is fetched in every averaging period. An empty plan is honoured as
        such and asks the source for nothing at all.

        When the station coordinates are known, a small bounding box around them
        keeps the responses small. Otherwise all of Austria has to be scanned
        and the station is filtered out afterwards.
        """
        if latitude is not None and longitude is not None:
            bbox = (
                latitude - STATION_BBOX_PADDING,
                latitude + STATION_BBOX_PADDING,
                longitude - STATION_BBOX_PADDING,
                longitude + STATION_BBOX_PADDING,
            )
        else:
            bbox = AT_BBOX

        answer = await self._async_collect(
            bbox,
            station_ids=(station_id,),
            queries=ALL_QUERIES if queries is None else queries,
            parallel=SEARCH_PARALLEL,
        )
        return answer.stations.get(station_id)

    async def async_fetch_group(
        self,
        bbox: tuple[float, float, float, float],
        station_ids: Collection[str],
        queries: Sequence[tuple[str, str]],
    ) -> AustrianAirQualityAnswer:
        """Fetch several stations that share one bounding box.

        The interface is queried by rectangle, not by station, so the answer for
        one station already contains every other station inside the same
        rectangle. Asking once for all of them therefore costs exactly what
        asking for a single one costs, and the number of requests per cycle
        stops following the number of stations.

        The answer holds only the requested stations, keyed by id. A station the
        source does not report at the moment is simply absent, exactly as a
        single fetch would return ``None`` for it.
        """
        return await self._async_collect(bbox, station_ids=station_ids, queries=queries)

    async def _async_collect(
        self,
        bbox: tuple[float, float, float, float],
        station_ids: Collection[str] | None = None,
        queries: Sequence[tuple[str, str]] = ALL_QUERIES,
        parallel: int = 1,
    ) -> AustrianAirQualityAnswer:
        """Query a plan for a bounding box and group the results by station.

        A query that fails is asked once more at the end of the round.
        Individual failures are tolerated; only a complete failure of all
        requests is raised, so one flaky parameter does not take the whole
        station down.
        """
        stations: dict[str, AustrianAirQualityStation] = {}
        plan = _queries(queries)
        if not plan:
            return AustrianAirQualityAnswer()
        answers: list[dict[str, AustrianAirQualityMeasurement] | None]
        answers = [None] * len(plan)
        failed: dict[str, str] = {}
        waiting = iter(range(len(plan)))

        async def _ask(index: int) -> None:
            """Send one query and note its answer or its failure."""
            key, component, api_meantype = plan[index]
            try:
                answers[index] = await self._async_fetch_pollutant(
                    bbox, component, api_meantype
                )
            except AustrianAirQualityApiError as err:
                # Whoever called decides whether this is worth a log entry: a
                # source that is down would write one per query and cycle.
                _LOGGER.debug("Error retrieving %s: %s", key, err)
                failed[key] = str(err)
            else:
                failed.pop(key, None)

        async def _work_through() -> None:
            """Take queries off the plan, with a pause between two of them."""
            first = True
            for index in waiting:
                if not first:
                    await asyncio.sleep(REQUEST_DELAY)
                first = False
                await _ask(index)

        await asyncio.gather(*(_work_through() for _ in range(parallel)))

        delay = RETRY_DELAY
        for index in [i for i, answer in enumerate(answers) if answer is None]:
            await asyncio.sleep(delay)
            delay = REQUEST_DELAY
            await _ask(index)
            if all(answer is None for answer in answers):
                # Nothing has worked, this second attempt included. That is not
                # a flaky request but a source that is down, and asking it for
                # the rest once more would only add to its troubles.
                raise AustrianAirQualityConnectionError(
                    f"None of the air quality requests succeeded: {failed[plan[index][0]]}"
                )

        # Put together in the order of the plan, whichever answer came first.
        for (key, _, _), measurements in zip(plan, answers):
            for measurement in (measurements or {}).values():
                if station_ids is not None and measurement.station_id not in station_ids:
                    continue
                station = stations.get(measurement.station_id)
                if station is None:
                    station = AustrianAirQualityStation(
                        station_id=measurement.station_id,
                        station_name=measurement.station_name,
                        location=measurement.location,
                        owner=measurement.owner,
                        latitude=measurement.latitude,
                        longitude=measurement.longitude,
                        altitude=measurement.altitude,
                    )
                    stations[measurement.station_id] = station
                station.measurements[key] = measurement

        return AustrianAirQualityAnswer(stations=stations, failed=failed)

    async def _async_fetch_pollutant(
        self,
        bbox: tuple[float, float, float, float],
        component: str,
        meantype: str,
    ) -> dict[str, AustrianAirQualityMeasurement]:
        """Fetch all stations in a bounding box for a parameter.

        bbox is (lat_start, lat_end, lng_start, lng_end).
        Returns: station_id -> AustrianAirQualityMeasurement.
        """
        lat_start, lat_end, lng_start, lng_end = bbox
        params = {
            "runmode": "values_json",
            "LAT_START": f"{lat_start:.6f}",
            "LAT_END": f"{lat_end:.6f}",
            "LNG_START": f"{lng_start:.6f}",
            "LNG_END": f"{lng_end:.6f}",
            "MEANTYPE": meantype,
            "COMPONENT": component,
        }

        try:
            async with self._session.get(
                BASE_URL,
                params=params,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                if response.status != 200:
                    raise AustrianAirQualityConnectionError(
                        f"HTTP {response.status} for {component}/{meantype}"
                    )
                # The interface responds with text/plain instead of JSON.
                text = await response.text()
        except asyncio.TimeoutError as err:
            raise AustrianAirQualityConnectionError(
                f"Timeout for {component}/{meantype}"
            ) from err
        except aiohttp.ClientError as err:
            raise AustrianAirQualityConnectionError(
                f"Connection error for {component}/{meantype}: {err}"
            ) from err

        try:
            payload = json.loads(text)
        except ValueError as err:
            raise AustrianAirQualityConnectionError(
                f"Response for {component}/{meantype} is not valid JSON"
            ) from err

        # A rectangle without a reporting station is answered with an empty
        # list. Anything else than a list means that the interface has changed,
        # and taking that for "no stations" would hide it.
        stations = payload.get("stations") if isinstance(payload, dict) else None
        if not isinstance(stations, list):
            raise AustrianAirQualityConnectionError(
                f"Response for {component}/{meantype} has an unknown format"
            )

        result: dict[str, AustrianAirQualityMeasurement] = {}
        for entry in stations:
            if not isinstance(entry, dict):
                continue
            measurement = _parse_measurement(entry)
            if measurement is not None:
                result[measurement.station_id] = measurement
        return result
