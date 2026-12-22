"""Config flow for Austrian Air Quality."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    LocationSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.util import dt as dt_util

from . import selection
from .api import (
    AustrianAirQualityApi,
    AustrianAirQualityApiError,
    AustrianAirQualityConnectionError,
    AustrianAirQualityMeasurement,
    AustrianAirQualityStation,
    distance_km,
    match_rank,
)
from .const import (
    AT_BBOX,
    CONF_ADVANCED,
    CONF_DAILY,
    CONF_KIND,
    CONF_LOCATION,
    CONF_QUERY,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DATA_PREFETCHED,
    DEFAULT_RADIUS_KM,
    DOMAIN,
    KIND_RADIATION,
    MAX_RADIUS_KM,
    MEASUREMENT_KEYS,
    OPT_INDEXES,
    OPT_LOCATION,
    OPT_MEASUREMENTS,
    OPT_STATION_INDEX,
    POLLUTANT_LABELS,
)
from .radiation import RadiationStation, async_fetch_stations

_LOGGER = logging.getLogger(__name__)

# The picker stays readable up to roughly this many stations; beyond that the
# user is asked to narrow the search.
MAX_RESULTS = 40

# The radiation network answers in well under a second. Should it hang, the
# search for air quality stations must not have to sit out the full timeout.
RADIATION_SEARCH_TIMEOUT = 10

# Marks radiation stations in the shared picker. A symbol, because the labels
# are put together here and therefore not translated.
RADIATION_MARK = "☢"

type AnyStation = AustrianAirQualityStation | RadiationStation


def _format_pollutants(station: AustrianAirQualityStation) -> str:
    """Comma separated short labels of everything the station measures."""
    return ", ".join(POLLUTANT_LABELS[key] for key in station.pollutants)


def _cell(text: str) -> str:
    """Escape a value so it cannot break out of a markdown table cell."""
    return text.replace("|", r"\|")


def _format_distance(distance: float | None) -> str:
    """Distance in kilometres, or a dash when no reference point is known."""
    return "–" if distance is None else f"{distance:.1f} km"


def _format_approximate_distance(distance: float | None) -> str:
    """Whole kilometres: a radiation station's position is good to about one."""
    return "–" if distance is None else f"~{distance:.0f} km"


def _format_dose_rate(station: RadiationStation) -> str:
    """Current value of a radiation station, or a dash without a recent one."""
    if not station.is_current(dt_util.utcnow()):
        return "–"
    return f"{station.value:g} nSv/h"


def _name(station: AnyStation) -> str:
    """Name of a station of either network."""
    if isinstance(station, RadiationStation):
        return station.name
    return station.station_name


def _unique_id(station: AnyStation) -> str:
    """Id of a station's entry, which also keeps the two networks apart."""
    if isinstance(station, RadiationStation):
        return f"radiation_{station.station_id}"
    return station.station_id


def _format_time(measurement: AustrianAirQualityMeasurement) -> str:
    """Timestamp of a measurement, formatted for the details table."""
    if measurement.measured_at is not None:
        return measurement.measured_at.strftime("%d.%m.%Y %H:%M")
    return _cell(measurement.measured_at_raw or "–")


def _measurement_selector(keys: Iterable[str]) -> SelectSelector:
    """Checkbox list over measurement keys.

    Deliberately the catalogue and not what the station reports right now: a
    list built from the current values would leave a pollutant that is missing
    for the moment permanently unreachable for this entry.

    Which part of the catalogue is up to the caller: the setup asks for the
    freshest values and the daily means on steps of their own, the options flow
    for both at once. The labels are resolved per key from the ``measurements``
    translations, so no subset needs translations of its own.
    """
    return SelectSelector(
        SelectSelectorConfig(
            options=list(keys),
            multiple=True,
            mode=SelectSelectorMode.LIST,
            translation_key="measurements",
        )
    )


def _index_selector() -> SelectSelector:
    """Checkbox list over the pollutants the EAQI is defined for."""
    return SelectSelector(
        SelectSelectorConfig(
            options=list(selection.INDEX_KEYS),
            multiple=True,
            mode=SelectSelectorMode.LIST,
            translation_key="indexes",
        )
    )


def _extras_schema(options: Mapping[str, Any]) -> dict[Any, Any]:
    """The index and diagnostic entities, for the options flow.

    The setup spreads the same ground over two steps and answers the station
    index on the first one, so it builds its forms itself; here everything sits
    in one place, because someone who came to adjust knows what they are after.
    """
    return {
        vol.Required(
            OPT_INDEXES, default=list(selection.wanted_indexes(options))
        ): _index_selector(),
        vol.Required(
            OPT_STATION_INDEX, default=selection.wants_station_index(options)
        ): BooleanSelector(),
        vol.Required(
            OPT_LOCATION, default=selection.wants_location(options)
        ): BooleanSelector(),
    }


class AustrianAirQualityConfigFlow(ConfigFlow, domain=DOMAIN):
    """Guides the user from a location or a name to a concrete station."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> AustrianAirQualityOptionsFlow:
        """Let an existing station be changed after the fact."""
        return AustrianAirQualityOptionsFlow()

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """A radiation station has a single value, so nothing to choose."""
        return config_entry.data.get(CONF_KIND) != KIND_RADIATION

    def __init__(self) -> None:
        """Initialize flow state."""
        self._candidates: list[AnyStation] = []
        self._distances: dict[str, float] = {}
        self._all_stations: list[AustrianAirQualityStation] | None = None
        self._station_search: asyncio.Task[list[AustrianAirQualityStation]] | None
        self._station_search = None
        self._selected: AustrianAirQualityStation | None = None
        self._prefetch: asyncio.Task[AustrianAirQualityStation | None] | None = None
        self._prefetch_for: str | None = None
        self._options: dict[str, Any] = {}
        self._radiation_stations: list[RadiationStation] | None = None
        self._selected_radiation: RadiationStation | None = None
        # Which network did not answer the last search, as an error key.
        self._unreachable: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick how to look for a station.

        Both ways need the same list, and it takes the source several seconds
        to deliver it. Asking for it now lets most of that pass while the user
        is still busy with the map or the search term.
        """
        self._start_station_search()
        return self.async_show_menu(
            step_id="user", menu_options=["location", "name"]
        )

    async def async_step_location(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Search for stations around a point on the map."""
        errors: dict[str, str] = {}

        if user_input is not None:
            location = user_input[CONF_LOCATION]
            latitude = float(location[CONF_LATITUDE])
            longitude = float(location[CONF_LONGITUDE])
            radius_km = float(user_input[CONF_RADIUS])

            stations = await self._async_both_networks()
            # Both lists cover the whole country, so cut them back to the
            # circle the user actually drew on the map.
            self._distances = {}
            within: list[AnyStation] = []
            for station in stations:
                if station.latitude is None or station.longitude is None:
                    continue
                distance = distance_km(
                    latitude, longitude, station.latitude, station.longitude
                )
                if distance <= radius_km:
                    self._distances[_unique_id(station)] = distance
                    within.append(station)

            remaining = self._drop_configured(within)
            if not remaining:
                errors["base"] = self._nothing_to_offer(within)
            else:
                self._candidates = sorted(
                    remaining,
                    key=lambda station: self._distances[_unique_id(station)],
                )
                return await self.async_step_station()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_LOCATION,
                    default={
                        CONF_LATITUDE: self.hass.config.latitude,
                        CONF_LONGITUDE: self.hass.config.longitude,
                    },
                ): LocationSelector(),
                # The radius lives in its own field rather than in the location
                # selector, whose built-in radius is fixed to metres.
                vol.Required(
                    CONF_RADIUS, default=DEFAULT_RADIUS_KM
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=MAX_RADIUS_KM,
                        step=1,
                        unit_of_measurement="km",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="location", data_schema=schema, errors=errors
        )

    async def async_step_name(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Search for stations by name or municipality."""
        errors: dict[str, str] = {}

        if user_input is not None:
            query = str(user_input[CONF_QUERY])
            stations = await self._async_both_networks()
            # The address is searched as well, so that a municipality or a
            # district finds the station standing there. Radiation stations
            # publish no address, so for them the name is all there is.
            matches: list[AnyStation] = []
            ranks: dict[str, int] = {}
            for station in stations:
                address = (
                    ""
                    if isinstance(station, RadiationStation)
                    else station.location or ""
                )
                rank = match_rank(query, _name(station), address)
                if rank is not None:
                    ranks[_unique_id(station)] = rank
                    matches.append(station)

            # Among equally good matches the nearest station to home comes
            # first, so the closest "Graz ..." is the one offered.
            self._distances = self._distances_from_home(matches)
            remaining = self._drop_configured(matches)
            if not remaining:
                errors["base"] = self._nothing_to_offer(matches)
            elif len(remaining) > MAX_RESULTS:
                errors["base"] = "too_many_stations"
            else:
                self._candidates = sorted(
                    remaining,
                    key=lambda station: (
                        ranks[_unique_id(station)],
                        self._distances.get(_unique_id(station), float("inf")),
                    ),
                )
                return await self.async_step_station()

        schema = vol.Schema(
            {vol.Required(CONF_QUERY): TextSelector(TextSelectorConfig())}
        )
        return self.async_show_form(
            step_id="name", data_schema=schema, errors=errors
        )

    async def async_step_station(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the stations that were found."""
        if user_input is not None:
            picked = next(
                station
                for station in self._candidates
                if _unique_id(station) == user_input[CONF_STATION_ID]
            )
            if isinstance(picked, RadiationStation):
                self._cancel_prefetch()
                self._selected = None
                self._selected_radiation = picked
                return await self.async_step_radiation()
            self._selected_radiation = None
            self._selected = picked
            self._start_prefetch(picked)
            return await self.async_step_details()

        options = [
            SelectOptionDict(
                value=_unique_id(station), label=self._picker_label(station)
            )
            for station in self._candidates[:MAX_RESULTS]
        ]

        schema = vol.Schema(
            {
                vol.Required(CONF_STATION_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=options, mode=SelectSelectorMode.DROPDOWN
                    )
                )
            }
        )
        # With one network missing the list is still worth offering, but not
        # without saying so. The error does not keep the form from being sent.
        errors = {"base": self._unreachable} if self._unreachable else {}
        return self.async_show_form(
            step_id="station", data_schema=schema, errors=errors
        )

    async def async_step_radiation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the selected radiation station before adding it."""
        station = self._selected_radiation
        if station is None:
            return await self.async_step_user()

        measured_at = station.measured_at
        return self.async_show_menu(
            step_id="radiation",
            menu_options=["radiation_confirm", "station", "user"],
            description_placeholders={
                "station": station.name,
                "distance": _format_approximate_distance(
                    self._distances.get(_unique_id(station))
                ),
                "value": _format_dose_rate(station),
                "time": dt_util.as_local(measured_at).strftime("%d.%m.%Y %H:%M")
                if measured_at is not None
                else "–",
            },
        )

    async def async_step_radiation_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the radiation station. It has one value, so nothing to choose."""
        station = self._selected_radiation
        if station is None:
            return await self.async_step_user()

        await self.async_set_unique_id(_unique_id(station))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=station.name,
            data={
                CONF_KIND: KIND_RADIATION,
                CONF_STATION_ID: station.station_id,
                CONF_STATION_NAME: station.name,
            },
        )

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what the selected station measures before adding it."""
        if self._selected is None:
            return await self.async_step_user()
        station = self._selected

        rows = "\n".join(
            "| {label} | {value} {unit} | {time} |".format(
                label=POLLUTANT_LABELS[key],
                value=f"{station.measurements[key].value:g}",
                unit=_cell(station.measurements[key].unit),
                time=_format_time(station.measurements[key]),
            )
            for key in station.pollutants
        )

        return self.async_show_menu(
            step_id="details",
            menu_options=["confirm", "station", "user"],
            description_placeholders={
                "station": station.station_name,
                "address": station.location or "–",
                "owner": station.owner or "–",
                "distance": _format_distance(
                    self._distances.get(station.station_id)
                ),
                "measurements": rows,
            },
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the freshest value of each pollutant, plus the station index.

        The short end of the catalogue on purpose. Offering all fourteen
        measurements here buried the one question nearly everyone answers - which
        pollutants am I interested in - under a list twice as long, and left a
        setup that never looked further with around twenty entities per station.

        The station index sits here rather than behind the switch because it is
        the one number a station can be summed up in, and the daily means and
        sub-indices behind it are the second thoughts.
        """
        if self._selected is None:
            return await self.async_step_user()
        station = self._selected

        if user_input is not None:
            self._options = selection.default_for_confirm(station.pollutants)
            self._options[OPT_MEASUREMENTS] = list(user_input[OPT_MEASUREMENTS])
            self._options[OPT_STATION_INDEX] = user_input[OPT_STATION_INDEX]
            if user_input[CONF_ADVANCED]:
                return await self.async_step_extras()
            return await self._async_create_entry()

        defaults = selection.default_for_confirm(
            self._preselected_pollutants(station)
        )
        schema = vol.Schema(
            {
                vol.Required(
                    OPT_MEASUREMENTS, default=defaults[OPT_MEASUREMENTS]
                ): _measurement_selector(selection.CURRENT_KEYS),
                vol.Required(
                    OPT_STATION_INDEX, default=defaults[OPT_STATION_INDEX]
                ): BooleanSelector(),
                vol.Required(CONF_ADVANCED, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="confirm",
            data_schema=schema,
            description_placeholders={"station": station.station_name},
        )

    async def async_step_extras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the daily means, the sub-indices and the coordinates entity.

        Everything the first step deliberately left out. The station index is
        not repeated here - it was answered there, and asking twice would read
        like two different questions.

        The daily means are collected under their own key and folded back into
        the one stored measurement list on the way out, so the split stays
        inside this form and the options keep the shape every other module
        reads.
        """
        current = [
            key
            for key in self._options.get(OPT_MEASUREMENTS, ())
            if key in selection.CURRENT_KEYS
        ]

        if user_input is not None:
            daily = set(user_input[CONF_DAILY])
            chosen = set(current)
            self._options[OPT_MEASUREMENTS] = [
                key for key in MEASUREMENT_KEYS if key in chosen or key in daily
            ]
            self._options[OPT_INDEXES] = list(user_input[OPT_INDEXES])
            self._options[OPT_LOCATION] = user_input[OPT_LOCATION]
            return await self._async_create_entry()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_DAILY, default=self._preselected_daily(current)
                ): _measurement_selector(selection.DAILY_KEYS),
                vol.Required(
                    OPT_INDEXES,
                    default=list(
                        selection.default_options(reported=current)[OPT_INDEXES]
                    ),
                ): _index_selector(),
                vol.Required(OPT_LOCATION, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="extras", data_schema=schema)

    def _prefetched(self) -> AustrianAirQualityStation | None:
        """The prefetch for the chosen station, if it happens to be finished.

        It knows the daily means as well, which the picker never loaded.
        Waiting for it would cost the user half a minute for a preselection
        they can change on the spot, so it is used only when it is already in.
        """
        task = self._prefetch
        if (
            task is not None
            and task.done()
            and not task.cancelled()
            and task.exception() is None
        ):
            return task.result()
        return None

    def _preselected_pollutants(
        self, station: AustrianAirQualityStation
    ) -> list[str]:
        """Pollutants to tick on the first step: what the station reports."""
        complete = self._prefetched()
        if complete is not None:
            return list(complete.pollutants)
        return list(station.pollutants)

    def _preselected_daily(self, chosen: Iterable[str]) -> list[str]:
        """Daily mean keys to tick on the second step.

        The counterparts of the first step's choice. Where the prefetch is in,
        a daily mean the source does not publish for this station is dropped
        from it; without that knowledge, assuming it exists is the friendlier
        guess, because an entity without a value is visible and one click away
        from being switched off while a missing one is neither.
        """
        counterparts = selection.daily_counterparts(chosen)
        complete = self._prefetched()
        if complete is None:
            return list(counterparts)
        return [key for key in counterparts if key in complete.measurements]

    async def _async_create_entry(self) -> ConfigFlowResult:
        """Create the config entry for the selected station."""
        if self._selected is None:
            return await self.async_step_user()
        station = self._selected

        await self.async_set_unique_id(station.station_id)
        self._abort_if_unique_id_configured()

        # Hand the full measurements over to the setup that follows, so it does
        # not repeat the round of requests that has been running in the
        # background since this station was picked.
        complete = await self._async_take_prefetch(station.station_id)
        if complete is not None:
            prefetched = self.hass.data.setdefault(DOMAIN, {}).setdefault(
                DATA_PREFETCHED, {}
            )
            prefetched[station.station_id] = (dt_util.utcnow(), complete)

        return self.async_create_entry(
            title=station.station_name,
            data={
                CONF_STATION_ID: station.station_id,
                CONF_STATION_NAME: station.station_name,
                CONF_LATITUDE: station.latitude,
                CONF_LONGITUDE: station.longitude,
            },
            options=self._options,
        )

    def _start_prefetch(self, station: AustrianAirQualityStation) -> None:
        """Begin loading everything the chosen station reports.

        The picker only knows the current values, while the entry also needs
        the daily means. Fetching those while the review screen is on display
        means most of the wait is over by the time the station is confirmed.
        """
        if self._prefetch is not None and self._prefetch_for == station.station_id:
            return
        self._cancel_prefetch()

        api = AustrianAirQualityApi(async_get_clientsession(self.hass))
        self._prefetch_for = station.station_id
        self._prefetch = self.hass.async_create_background_task(
            api.async_fetch_station_data(
                station.station_id, station.latitude, station.longitude
            ),
            f"{DOMAIN} prefetch {station.station_id}",
        )

    def _cancel_prefetch(self) -> None:
        """Drop a running prefetch, for instance after picking another station."""
        if self._prefetch is not None and not self._prefetch.done():
            self._prefetch.cancel()
        self._prefetch = None
        self._prefetch_for = None

    async def _async_take_prefetch(
        self, station_id: str
    ) -> AustrianAirQualityStation | None:
        """Wait for the prefetch of this station and hand over its result.

        Waiting here is never slower than letting the setup fetch by itself,
        and a failed request simply leaves that to the setup.
        """
        if self._prefetch is None or self._prefetch_for != station_id:
            return None
        try:
            return await self._prefetch
        except (AustrianAirQualityApiError, asyncio.CancelledError) as err:
            _LOGGER.debug("Prefetch for %s failed: %s", station_id, err)
            return None
        finally:
            self._prefetch = None
            self._prefetch_for = None

    @callback
    def async_remove(self) -> None:
        """Clean up when the flow is abandoned.

        Deliberately synchronous despite the name: Home Assistant calls this
        hook without awaiting it, so a coroutine would only be created and
        dropped, and the prefetch would keep running until it finished by
        itself.
        """
        self._cancel_prefetch()
        if self._station_search is not None:
            self._station_search.cancel()

    def _picker_label(self, station: AnyStation) -> str:
        """One line of the picker: name, distance and what is measured."""
        distance = self._distances.get(_unique_id(station))
        if isinstance(station, RadiationStation):
            formatted = _format_approximate_distance(distance)
            measures = f"{RADIATION_MARK} {_format_dose_rate(station)}"
        else:
            formatted = _format_distance(distance)
            measures = _format_pollutants(station)
        parts = (_name(station), formatted if self._distances else None, measures)
        return " · ".join(part for part in parts if part)

    def _distances_from_home(self, stations: Iterable[AnyStation]) -> dict[str, float]:
        """Distance of each station to the Home Assistant home coordinates."""
        home_lat = self.hass.config.latitude
        home_lon = self.hass.config.longitude
        if home_lat is None or home_lon is None:
            return {}
        return {
            _unique_id(station): distance_km(
                home_lat, home_lon, station.latitude, station.longitude
            )
            for station in stations
            if station.latitude is not None and station.longitude is not None
        }

    def _drop_configured(self, stations: list[AnyStation]) -> list[AnyStation]:
        """Hide stations that already have a config entry."""
        configured = self._async_current_ids()
        return [
            station for station in stations if _unique_id(station) not in configured
        ]

    def _nothing_to_offer(self, found: list[AnyStation]) -> str:
        """Why a search came back without a station to pick, as an error key.

        Everything found being set up already is a different situation than
        finding nothing at all, and with a network missing neither can be said.
        """
        if self._unreachable:
            return "cannot_connect"
        return "all_configured" if found else "no_stations"

    async def _async_both_networks(self) -> list[AnyStation]:
        """Stations of both networks, asked at the same time.

        They are run by different operators, so one being down is no reason to
        withhold the other. Which one was missing is kept for the picker.
        """
        results = await asyncio.gather(
            self._async_all_stations(),
            self._async_radiation_stations(),
            return_exceptions=True,
        )
        self._unreachable = None
        stations: list[AnyStation] = []
        for key, result in zip(("air_unavailable", "radiation_unavailable"), results):
            if isinstance(result, (AustrianAirQualityApiError, TimeoutError)):
                _LOGGER.warning("Station search failed (%s): %r", key, result)
                self._unreachable = key
            elif isinstance(result, BaseException):
                raise result
            else:
                stations.extend(result)
        return stations

    async def _async_radiation_stations(self) -> list[RadiationStation]:
        """The whole radiation network, fetched at most once per flow."""
        if self._radiation_stations is None:
            async with asyncio.timeout(RADIATION_SEARCH_TIMEOUT):
                stations = await async_fetch_stations(
                    async_get_clientsession(self.hass)
                )
            self._radiation_stations = list(stations.values())
        return self._radiation_stations

    async def _async_all_stations(self) -> list[AustrianAirQualityStation]:
        """All reporting stations in Austria, fetched at most once per flow."""
        if self._all_stations is None:
            search = self._start_station_search()
            try:
                # Shielded, so that a request the browser gave up on leaves the
                # search running for the next one.
                self._all_stations = await asyncio.shield(search)
            except asyncio.CancelledError:
                if not search.cancelled():
                    raise
                raise AustrianAirQualityConnectionError(
                    "The station search was abandoned"
                ) from None
        return self._all_stations

    def _start_station_search(self) -> asyncio.Task[list[AustrianAirQualityStation]]:
        """The running or finished search, a new one if the last one failed."""
        search = self._station_search
        if search is None or (
            search.done() and (search.cancelled() or search.exception() is not None)
        ):
            api = AustrianAirQualityApi(async_get_clientsession(self.hass))
            search = self.hass.async_create_background_task(
                api.async_get_stations(AT_BBOX), f"{DOMAIN} station search"
            )
            # A flow closed early never collects the result. Looking at it here
            # keeps asyncio from reporting a failure as unnoticed.
            search.add_done_callback(lambda task: task.cancelled() or task.exception())
            self._station_search = search
        return search


class AustrianAirQualityOptionsFlow(OptionsFlow):
    """Change what an already configured station tracks.

    The full extent in one form, unlike the setup, which only asks for the
    measurements. Every list is the catalogue, so a pollutant the station was
    not reporting on the day it was added can be switched on here.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and store the selection."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    OPT_MEASUREMENTS: list(user_input[OPT_MEASUREMENTS]),
                    OPT_INDEXES: list(user_input[OPT_INDEXES]),
                    OPT_STATION_INDEX: user_input[OPT_STATION_INDEX],
                    OPT_LOCATION: user_input[OPT_LOCATION],
                }
            )

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    OPT_MEASUREMENTS,
                    default=list(selection.wanted_measurements(options)),
                ): _measurement_selector(MEASUREMENT_KEYS),
                **_extras_schema(options),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={"station": self.config_entry.title},
        )
