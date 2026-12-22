"""Unit tests for the parsing and query order of the map interface client.

``api`` imports its siblings and ``aiohttp``, so it cannot be loaded from its
file alone. A stand-in package is registered under a name of its own and
pointed at the integration directory, the same way ``test_selection`` does it,
and a minimal ``aiohttp`` stand-in covers the import where the real package is
missing. Nothing here touches the network, so the stub is never called:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_PACKAGE = "austrian_air_quality_under_test"
_SOURCE = (
    Path(__file__).resolve().parents[1] / "custom_components" / "austrian_air_quality"
)

if _PACKAGE not in sys.modules:
    _stand_in = types.ModuleType(_PACKAGE)
    _stand_in.__path__ = [str(_SOURCE)]  # type: ignore[attr-defined]
    sys.modules[_PACKAGE] = _stand_in

try:  # pragma: no cover - depends on the interpreter the tests run on
    import aiohttp  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - the bare interpreter case
    _aiohttp = types.ModuleType("aiohttp")
    for _name in ("ClientSession", "ClientTimeout", "ClientError"):
        setattr(_aiohttp, _name, type(_name, (Exception,), {}))
    sys.modules["aiohttp"] = _aiohttp

api = importlib.import_module(f"{_PACKAGE}.api")

CET = timezone(timedelta(hours=1))


class TestParseMeasurementTime(unittest.TestCase):
    """The timestamp the interface puts on every measurement."""

    def setUp(self) -> None:
        # The "no offset" warning fires once per process; every test that cares
        # about it starts from the same state.
        api._missing_offset_warned = False

    def test_the_documented_format_parses(self) -> None:
        self.assertEqual(
            api.parse_measurement_time("28 Aug 2026 13:30:00 GMT+0100"),
            datetime(2026, 8, 28, 13, 30, 0, tzinfo=CET),
        )

    def test_every_english_month_parses(self) -> None:
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        for number, month in enumerate(months, start=1):
            with self.subTest(month=month):
                parsed = api.parse_measurement_time(
                    f"2 {month} 2026 00:00:00 GMT+0100"
                )
                assert parsed is not None
                self.assertEqual(parsed.month, number)

    def test_german_month_abbreviations_parse(self) -> None:
        # Everything the endpoint would name differently in German, including
        # the Austrian "Jän". Without these the timestamp silently disappears.
        german = (("Jän", 1), ("Mär", 3), ("Mai", 5), ("Okt", 10), ("Dez", 12))
        for month, number in german:
            with self.subTest(month=month):
                parsed = api.parse_measurement_time(
                    f"2 {month} 2026 00:00:00 GMT+0100"
                )
                assert parsed is not None
                self.assertEqual(parsed.month, number)

    def test_an_unknown_month_yields_none(self) -> None:
        self.assertIsNone(api.parse_measurement_time("2 Foo 2026 00:00:00 GMT+0100"))

    def test_the_offset_is_used_as_provided(self) -> None:
        parsed = api.parse_measurement_time("2 Sep 2026 12:00:00 GMT+0200")
        assert parsed is not None
        self.assertEqual(parsed.utcoffset(), timedelta(hours=2))
        self.assertEqual(
            parsed.astimezone(timezone.utc),
            datetime(2026, 9, 2, 10, 0, 0, tzinfo=timezone.utc),
        )

    def test_a_negative_offset_is_used_as_provided(self) -> None:
        parsed = api.parse_measurement_time("2 Sep 2026 12:00:00 GMT-0130")
        assert parsed is not None
        self.assertEqual(parsed.utcoffset(), -timedelta(hours=1, minutes=30))

    def test_a_missing_offset_is_read_as_cet(self) -> None:
        # Reading it as UTC would move every timestamp by an hour, and nothing
        # about the value would look wrong.
        with self.assertLogs(api._LOGGER, level="WARNING"):
            parsed = api.parse_measurement_time("2 Sep 2026 00:00:00")
        assert parsed is not None
        self.assertEqual(parsed.utcoffset(), timedelta(hours=1))
        self.assertEqual(
            parsed.astimezone(timezone.utc),
            datetime(2026, 9, 1, 23, 0, 0, tzinfo=timezone.utc),
        )

    def test_the_missing_offset_is_only_warned_about_once(self) -> None:
        with self.assertLogs(api._LOGGER, level="WARNING") as captured:
            api.parse_measurement_time("2 Sep 2026 00:00:00")
        self.assertEqual(len(captured.records), 1)
        with self.assertNoLogs(api._LOGGER, level="WARNING"):
            api.parse_measurement_time("3 Sep 2026 00:00:00")

    def test_a_complete_timestamp_does_not_warn(self) -> None:
        with self.assertNoLogs(api._LOGGER, level="WARNING"):
            api.parse_measurement_time("2 Sep 2026 00:00:00 GMT+0100")

    def test_broken_input_yields_none(self) -> None:
        for raw in (
            None,
            "",
            "   ",
            "not a timestamp",
            "31 Feb 2026 00:00:00 GMT+0100",
            "2 Sep 2026 25:00:00 GMT+0100",
            "2026-09-02T00:00:00+01:00",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(api.parse_measurement_time(raw))


class TestToFloat(unittest.TestCase):
    """Values arrive with a comma or a decimal point, depending on the field."""

    def test_both_decimal_separators_parse(self) -> None:
        self.assertEqual(api._to_float("12,5"), 12.5)
        self.assertEqual(api._to_float("12.5"), 12.5)
        self.assertEqual(api._to_float(7), 7.0)

    def test_unusable_values_yield_none(self) -> None:
        for raw in (None, "", "n/a", {}):
            with self.subTest(raw=raw):
                self.assertIsNone(api._to_float(raw))


class TestParseMeasurement(unittest.TestCase):
    """A single station entry out of the JSON response."""

    def _entry(self, **overrides: object) -> dict:
        entry = {
            "stationid": "S123",
            "value": "12,5",
            "unit": "µg/m³",
            "time": "28 Aug 2026 13:30:00 GMT+0100",
            "valueclass": "2",
            "MetaInfo": {"Name": "Graz Süd", "Location": "Graz", "Owner": "Land"},
            "gml$Point": {"gml$coord": {"X": "15,45", "Y": "47,05", "Z": "340"}},
        }
        entry.update(overrides)
        return entry

    def test_a_complete_entry_parses(self) -> None:
        measurement = api._parse_measurement(self._entry())
        assert measurement is not None
        self.assertEqual(measurement.station_id, "S123")
        self.assertEqual(measurement.station_name, "Graz Süd")
        self.assertEqual(measurement.value, 12.5)
        # X is the longitude and Y the latitude, despite the EPSG:31287 label.
        self.assertEqual(measurement.longitude, 15.45)
        self.assertEqual(measurement.latitude, 47.05)
        self.assertEqual(
            measurement.measured_at, datetime(2026, 8, 28, 13, 30, 0, tzinfo=CET)
        )

    def test_an_unparsable_time_keeps_the_raw_value(self) -> None:
        measurement = api._parse_measurement(self._entry(time="gestern"))
        assert measurement is not None
        self.assertIsNone(measurement.measured_at)
        self.assertEqual(measurement.measured_at_raw, "gestern")

    def test_entries_without_id_or_value_are_dropped(self) -> None:
        for entry in (
            self._entry(stationid=None),
            self._entry(stationid=""),
            self._entry(value=None),
            self._entry(value="n/a"),
            {},
        ):
            with self.subTest(entry=entry):
                self.assertIsNone(api._parse_measurement(entry))

    def test_missing_metadata_falls_back_to_the_station_id(self) -> None:
        measurement = api._parse_measurement(
            {"stationid": "S1", "value": "1", "unit": "µg/m³"}
        )
        assert measurement is not None
        self.assertEqual(measurement.station_name, "S1")
        self.assertIsNone(measurement.latitude)
        self.assertIsNone(measurement.measured_at)


class TestMatchRank(unittest.TestCase):
    """Which stations a search term finds, and which of them come first."""

    def test_start_of_a_word_beats_the_middle_of_one(self) -> None:
        self.assertEqual(api.match_rank("Linz", "Linz Neue Welt"), 0)
        self.assertEqual(
            api.match_rank("Linz", "Groß-Enzersdorf - Glinzendorf"), 1
        )

    def test_any_word_of_the_name_counts(self) -> None:
        for query in ("radetzky", "Enzersdorf", "neusiedl/see", "SÜD t"):
            name = "Wien-Radetzkystrasse Groß-Enzersdorf Neusiedl/See Süd Tiergarten"
            with self.subTest(query=query):
                self.assertEqual(api.match_rank(query, name), 0)

    def test_name_beats_address(self) -> None:
        street = "Klagenfurter Straße 1"
        self.assertEqual(api.match_rank("klagenfurt", "Klagenfurt", street), 0)
        self.assertEqual(api.match_rank("klagenfurt", "Villach", street), 2)
        self.assertEqual(api.match_rank("furt", "Villach", street), 3)
        self.assertEqual(api.match_rank("furt", "Klagenfurt", "Furtweg"), 1)

    def test_no_match(self) -> None:
        self.assertIsNone(api.match_rank("Graz", "Linz Neue Welt", "Hauptplatz"))

    def test_term_is_taken_literally(self) -> None:
        self.assertIsNone(api.match_rank(".*", "Linz Neue Welt"))
        self.assertEqual(api.match_rank(" St. P", "St. Pölten LRG"), 0)
        self.assertEqual(api.match_rank("(", "Linz (alt)"), 0)


class TestCollect(unittest.IsolatedAsyncioTestCase):
    """How the queries of a plan are spread out and put back together."""

    PLAN = [("pm10", "current"), ("no2", "current"), ("o3", "current")]

    def setUp(self) -> None:
        for name in ("REQUEST_DELAY", "RETRY_DELAY"):
            patcher = mock.patch.object(api, name, 0)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = api.AustrianAirQualityApi(session=None)
        self.open = self.most_open = 0
        self.failing: set[str] = set()
        # Components that fail this many times before they answer.
        self.flaky: dict[str, int] = {}
        self.asked: list[str] = []
        self.client._async_fetch_pollutant = self._fetch

    async def _fetch(self, bbox, component, meantype):
        self.asked.append(component)
        self.open += 1
        self.most_open = max(self.most_open, self.open)
        # The first query answers last, so the order has to be restored.
        for _ in range(10 if component.startswith("PM10") else 1):
            await asyncio.sleep(0)
        self.open -= 1
        self.flaky[component] = self.flaky.get(component, 0) - 1
        if component in self.failing or self.flaky[component] >= 0:
            raise api.AustrianAirQualityConnectionError("no answer")
        return {
            "06:1": api.AustrianAirQualityMeasurement(
                **{
                    field.name: None
                    for field in dataclasses.fields(api.AustrianAirQualityMeasurement)
                }
                | {"station_id": "06:1", "station_name": component}
            )
        }

    async def _collect(self, parallel: int):
        return await self.client._async_collect(
            (0, 1, 0, 1), queries=self.PLAN, parallel=parallel
        )

    async def test_updates_ask_one_after_the_other(self) -> None:
        await self._collect(1)
        self.assertEqual(self.most_open, 1)

    async def test_the_search_asks_two_at_a_time(self) -> None:
        answer = await self._collect(2)
        self.assertEqual(self.most_open, 2)
        self.assertEqual(
            list(answer.stations["06:1"].measurements), ["pm10", "no2", "o3"]
        )

    async def test_one_failure_only_costs_its_own_value(self) -> None:
        self.failing = {"NO2"}
        answer = await self._collect(2)
        self.assertEqual(list(answer.stations["06:1"].measurements), ["pm10", "o3"])
        self.assertEqual(answer.failed, {"no2": "no answer"})

    async def test_a_failed_query_is_asked_once_more(self) -> None:
        self.flaky = {"NO2": 1}
        answer = await self._collect(1)
        self.assertEqual(self.asked, ["PM10_K", "NO2", "O3", "NO2"])
        self.assertEqual(answer.failed, {})
        self.assertEqual(
            list(answer.stations["06:1"].measurements), ["pm10", "no2", "o3"]
        )

    async def test_nothing_but_failures_is_an_error(self) -> None:
        self.failing = {"PM10_K", "NO2", "O3"}
        with self.assertRaises(api.AustrianAirQualityConnectionError):
            await self._collect(2)

    async def test_a_source_that_is_down_is_not_asked_everything_twice(self) -> None:
        self.failing = {"PM10_K", "NO2", "O3"}
        with self.assertRaises(api.AustrianAirQualityConnectionError):
            await self._collect(1)
        self.assertEqual(self.asked, ["PM10_K", "NO2", "O3", "PM10_K"])


class _Response:
    """An answer of the source, as far as the client looks at it."""

    def __init__(self, text: str, status: int = 200) -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


class TestResponseFormat(unittest.IsolatedAsyncioTestCase):
    """An interface that has changed must not look like a quiet station."""

    async def _fetch(self, text: str, status: int = 200):
        session = mock.Mock()
        session.get = lambda *_, **__: _Response(text, status)
        client = api.AustrianAirQualityApi(session)
        with mock.patch.object(api.aiohttp, "ClientTimeout", mock.Mock()):
            return await client._async_fetch_pollutant((0, 1, 0, 1), "NO2", "HMW")

    async def test_no_station_in_the_rectangle_is_a_valid_answer(self) -> None:
        self.assertEqual(await self._fetch('{"stations": []}'), {})

    async def test_anything_else_is_an_error(self) -> None:
        for text in ('{"items": []}', "[]", '{"stations": null}', "null", "<html>"):
            with self.subTest(text=text):
                with self.assertRaises(api.AustrianAirQualityConnectionError):
                    await self._fetch(text)

    async def test_an_http_error_is_an_error(self) -> None:
        for status in (401, 403, 503):
            with self.subTest(status=status):
                with self.assertRaises(api.AustrianAirQualityConnectionError):
                    await self._fetch("", status)


if __name__ == "__main__":
    unittest.main()
