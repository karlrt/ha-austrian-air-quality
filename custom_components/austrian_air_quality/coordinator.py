"""One fetch cycle for the whole installation, and the per-entry views of it.

The source is queried by rectangle, not by station: one request answers for
every station inside the rectangle. Letting each config entry fetch for itself
therefore pays for the same answer once per station. Three stations around one
town used to mean three times the same request.

:class:`AustrianAirQualityHub` is the one place that fetches. It collects the
entries that are due, groups their stations into as few rectangles as they fit
into (see :mod:`grouping`), and asks each rectangle for what its own stations
need. The number of requests per cycle follows the number of rectangles and the
selections in them - not the number of stations.

:class:`AustrianAirQualityCoordinator` stays, one per entry, because that is
what the entities are bound to. It no longer fetches on its own: it is fed by
the hub, and where something does ask it to refresh - the setup of a new entry,
or `homeassistant.update_entity` on one of its sensors - it asks the hub for a
cycle rather than going to the source by itself.

What an answer means for the values on display is decided in :mod:`freshness`:
the last known readings stay until they are too old, whatever the reason that
no new ones arrive.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import freshness, grouping, schedule, selection
from .api import (
    AustrianAirQualityAnswer,
    AustrianAirQualityApi,
    AustrianAirQualityApiError,
    AustrianAirQualityStation,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MEANTYPE_DAILY,
    MEASUREMENT_KEYS,
    measurement_key,
)

_LOGGER = logging.getLogger(__name__)

type AustrianAirQualityConfigEntry = ConfigEntry["AustrianAirQualityCoordinator"]

# The publication grid in seconds. The source publishes half-hourly means and
# the update interval is one of them, so the two are the same number.
POLL_PERIOD: int = int(DEFAULT_SCAN_INTERVAL.total_seconds())

# How long a starting cycle waits for entries that are still being set up, in
# seconds. Long enough for the siblings of one installation, short enough to be
# nothing next to a cycle that takes half a minute of serial requests.
SETTLE_DELAY: float = 1.0


class AustrianAirQualityHub:
    """The single fetch cycle behind every entry of this installation."""

    def __init__(self, hass: HomeAssistant, api: AustrianAirQualityApi, phase: int) -> None:
        """Initialize the hub with the phase its cycles sit on."""
        self.hass = hass
        self.api = api
        self._phase = phase
        self._coordinators: dict[str, AustrianAirQualityCoordinator] = {}
        self._cycle: asyncio.Task[None] | None = None
        # Entries the next plan has to include. A cycle takes them over when it
        # fixes its plan, so whoever comes later ends up in the one after it.
        self._wanted: set[str] = set()
        # Entries awaiting the running cycle. They read their station off its
        # result, so pushing it to them as well would set the same data twice
        # and notify every entity twice with it.
        self._joined: set[str] = set()
        # What the last cycle came to, for the entries that were part of it.
        # Keyed by the coordinator and not by its station: a reloaded entry has
        # a new coordinator, whose selection the cycle has never seen.
        self._results: dict[
            AustrianAirQualityCoordinator,
            tuple[AustrianAirQualityStation | None, AustrianAirQualityApiError | None],
        ] = {}
        # Whether requests were failing in the last cycle. An outage is logged
        # when it begins and when it ends, not once per request and cycle.
        self._failing = False
        self._unsub_tick: CALLBACK_TYPE | None = None

    @callback
    def async_add(self, coordinator: AustrianAirQualityCoordinator) -> None:
        """Take a coordinator into the shared cycle."""
        self._coordinators[coordinator.config_entry.entry_id] = coordinator
        if self._unsub_tick is None:
            self._async_schedule_tick()

    @callback
    def async_remove(self, coordinator: AustrianAirQualityCoordinator) -> bool:
        """Drop a coordinator; returns whether the hub is now empty.

        An empty hub stops its timer, so an installation that has removed its
        last station does not keep fetching for nobody.
        """
        self._coordinators.pop(coordinator.config_entry.entry_id, None)
        if self._coordinators:
            return False
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None
        return True

    async def async_cycle(
        self, caller: AustrianAirQualityCoordinator | None = None
    ) -> tuple[AustrianAirQualityStation | None, AustrianAirQualityApiError | None]:
        """Run a cycle, or join the one already running.

        Several entries starting up at the same second must not turn into
        several cycles, so a cycle already in flight is awaited instead of a
        second one being started.

        An entry that came too late for the plan of the running cycle - it was
        added while that ran, or it became due - gets a second, fresh one rather
        than an answer that could not contain it.

        Returns the station of the caller, or what kept it from being fetched.
        """
        if caller is not None:
            self._wanted.add(caller.config_entry.entry_id)
        for _ in range(2):
            if self._cycle is None or self._cycle.done():
                self._joined = set()
                self._cycle = self.hass.async_create_task(
                    self._async_run(), f"{DOMAIN}_cycle"
                )
            cycle = self._cycle
            if caller is not None:
                self._joined.add(caller.config_entry.entry_id)
            await cycle
            if caller in self._results if caller is not None else not self._wanted:
                break
        if caller is None:
            return None, None
        return self._results.get(caller, (caller.data, None))

    async def _async_run(self) -> None:
        """Fetch what the entries that are due need, and hand out the results."""
        # Home Assistant sets the entries of an integration up side by side, so
        # the first of them reaches this point while its siblings are still
        # being created. Waiting a moment before the plan is fixed lets them
        # join the same cycle - which is the whole point - instead of finding
        # themselves left out of it and starting one of their own.
        await asyncio.sleep(SETTLE_DELAY)

        wanted, self._wanted = self._wanted, set()
        due = {
            coordinator.station_id: coordinator
            for entry_id, coordinator in self._coordinators.items()
            if entry_id in wanted
        }
        groups = grouping.boxes_for(
            {
                station_id: coordinator.station_coordinates
                for station_id, coordinator in due.items()
            }
        )
        results = {}
        requests = 0
        problems: list[str] = []

        for group in groups:
            members = [due[station_id] for station_id in group.station_ids]
            now = dt_util.utcnow()
            needed = {member: member.due_queries(now) for member in members}
            # Each rectangle has a plan of its own. A pollutant wanted at one
            # end of the country is no reason to ask for it at the other.
            plan = selection.in_plan_order(
                query for queries in needed.values() for query in queries
            )
            answer = AustrianAirQualityAnswer()
            error: AustrianAirQualityApiError | None = None
            if plan:
                requests += len(plan)
                try:
                    answer = await self.api.async_fetch_group(
                        group.bbox, group.station_ids, plan
                    )
                except AustrianAirQualityApiError as err:
                    # One failed rectangle is not the others' business: the
                    # stations of the ones that came through get fresh values.
                    error = err
                    problems.extend([str(err)] * len(plan))
                else:
                    problems.extend(answer.failed.values())

            now = dt_util.utcnow()
            for member in members:
                station = member.async_take(needed[member], answer, error, now)
                # As long as there is something current to show, a failure is
                # nobody's business but the log's.
                results[member] = (station, error if station is None else None)

        self._results = results
        self._log_outcome(requests, problems)
        _LOGGER.debug(
            "Cycle done: %d rectangle(s), %d request(s), %d of %d station(s) with values",
            len(groups),
            requests,
            sum(station is not None for station, _ in results.values()),
            len(results),
        )
        self._async_publish()

    @callback
    def _log_outcome(self, requests: int, problems: list[str]) -> None:
        """Say once that requests fail, and once that they work again."""
        if problems:
            if not self._failing:
                _LOGGER.warning(
                    "%d of %d air quality requests failed (%s). The last known"
                    " values stay until they are too old",
                    len(problems),
                    requests,
                    problems[0],
                )
            self._failing = True
        elif requests and self._failing:
            _LOGGER.info("The air quality requests work again")
            self._failing = False

    @callback
    def _async_publish(self) -> None:
        """Hand every entry of the cycle its station, unless it awaits it itself."""
        for coordinator, (station, error) in self._results.items():
            entry_id = coordinator.config_entry.entry_id
            if (
                entry_id in self._joined
                or self._coordinators.get(entry_id) is not coordinator
            ):
                continue
            if error is not None:
                coordinator.async_set_update_error(
                    UpdateFailed(f"Failed to retrieve air quality data: {error}")
                )
                continue
            coordinator.async_set_updated_data(station)

    @callback
    def _async_schedule_tick(self) -> None:
        """Put the next cycle on the publication grid.

        See :mod:`schedule`: anchoring to the clock rather than counting from
        the end of the previous fetch keeps the cycles from drifting past a
        grid boundary, and the phase keeps this installation off the second
        every other installation arrives on.
        """
        now = dt_util.utcnow()
        due = now + timedelta(
            seconds=schedule.seconds_until_next_slot(
                now.timestamp(), self._phase, POLL_PERIOD
            )
        )
        self._unsub_tick = async_track_point_in_utc_time(
            self.hass, self._async_tick, due
        )

    @callback
    def _async_tick(self, now: datetime) -> None:
        """Run a cycle for the entries whose turn it is, and line the next up.

        The timer keeps to the publication grid whatever the entries ask for;
        one with a longer interval sits out the slots in between.
        """
        self._unsub_tick = None
        if not self._coordinators:
            return
        self._async_schedule_tick()
        slot = schedule.slot_at(now.timestamp(), self._phase, POLL_PERIOD)
        due = {
            entry_id
            for entry_id, coordinator in self._coordinators.items()
            if coordinator.is_due(slot)
        }
        if not due:
            return
        self._wanted |= due
        self.hass.async_create_task(self._async_cycle_quietly(), f"{DOMAIN}_scheduled")

    async def _async_cycle_quietly(self) -> None:
        """A scheduled cycle reports through the entries, not through the task.

        Every entry learns of a failure from its own coordinator, which is where
        it belongs; letting it escape the task on top would only add an
        unhandled exception to the log.
        """
        try:
            await self.async_cycle()
        except Exception:  # noqa: BLE001 - a background task must not die silently
            _LOGGER.exception("Scheduled air quality cycle failed")


def _reports(station: AustrianAirQualityStation | None) -> bool:
    """Whether a station has any current value; a daily mean is none."""
    return station is not None and bool(station.pollutants)


class AustrianAirQualityCoordinator(DataUpdateCoordinator[AustrianAirQualityStation | None]):
    """The measurements of one station, as fed by the hub."""

    config_entry: AustrianAirQualityConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: AustrianAirQualityConfigEntry,
        hub: AustrianAirQualityHub,
        station_id: str,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{station_id}",
            # No interval of its own: the hub holds the schedule, because one
            # cycle serves every station at once.
            update_interval=None,
        )
        self.hub = hub
        self.station_id = station_id
        self.latitude = latitude
        self.longitude = longitude
        # When the source last answered for each daily mean, with or without one.
        self._daily_answered: dict[str, datetime] = {}
        # Set while something is missing that the next slot may well bring. A
        # long interval is a wish to be asked less often, not to be left without
        # values for hours because one request went wrong.
        self._retry = False

    @property
    def station_coordinates(self) -> tuple[float | None, float | None]:
        """Coordinates of the station, freshest first.

        The API repeats them with every measurement; the values captured when
        the station was added serve as a fallback while it reports nothing.
        """
        station = self.data
        if station is not None and station.latitude is not None and station.longitude is not None:
            return station.latitude, station.longitude
        return self.latitude, self.longitude

    def is_due(self, slot: int) -> bool:
        """Whether this entry takes part in the given slot of the grid."""
        minutes = selection.update_interval(self.config_entry.options)
        return self._retry or slot % (minutes * 60 // POLL_PERIOD) == 0

    def due_queries(self, now: datetime) -> tuple[tuple[str, str], ...]:
        """What this entry needs from the source at this moment.

        Everything its selection implies, minus the daily means that are
        already in: they change once a day.
        """
        readings = self.data.measurements if self.data is not None else {}
        due = []
        for pollutant, meantype in selection.required_queries(self.config_entry.options):
            key = measurement_key(pollutant, meantype)
            reading = readings.get(key)
            if meantype != MEANTYPE_DAILY or freshness.daily_is_due(
                reading.measured_at if reading else None,
                self._daily_answered.get(key),
                now,
            ):
                due.append((pollutant, meantype))
        return tuple(due)

    @callback
    def async_take(
        self,
        asked: tuple[tuple[str, str], ...],
        answer: AustrianAirQualityAnswer,
        error: AustrianAirQualityApiError | None,
        now: datetime,
    ) -> AustrianAirQualityStation | None:
        """Work out what is known about the station after a cycle."""
        keys = {measurement_key(*query) for query in asked}
        failed = keys if error is not None else keys & answer.failed.keys()
        self._daily_answered.update((key, now) for key in keys - failed)
        station = freshness.merged(
            self.data, answer.stations.get(self.station_id), keys, now
        )
        self._retry = bool(failed) or not _reports(station)
        return station

    @callback
    def async_take_prefetched(self, station: AustrianAirQualityStation) -> None:
        """Start on what the config flow has just fetched for this station."""
        current = freshness.merged(None, station, MEASUREMENT_KEYS, dt_util.utcnow())
        self._retry = not _reports(current)
        self.async_set_updated_data(current)

    async def _async_update_data(self) -> AustrianAirQualityStation | None:
        """Ask the hub for a cycle and take this station out of it.

        Reached from the setup of an entry and from an explicit refresh of one
        of its entities. Entries asking at the same moment share the cycle
        instead of multiplying the requests.
        """
        station, error = await self.hub.async_cycle(self)
        if error is not None:
            raise UpdateFailed(f"Failed to retrieve air quality data: {error}")
        return station
