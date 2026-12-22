"""Unit tests for the radiation early warning system client.

Covers parsing and the pixel-to-coordinate conversion. Loaded through the same
stand-in package as ``test_api``; nothing here touches the network:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
radiation = importlib.import_module(f"{_PACKAGE}.radiation")


def _item(**changes: object) -> dict:
    """A station as the interface publishes it (2026-12-22)."""
    return {
        "nummer": "AT1420",
        "name": "Graz ZAMG",
        "koordinatenX": 531,
        "koordinatenY": 257,
        "messwert": 92,
    } | changes


def _parse_one(**changes: object):
    return radiation.parse_stations({"time": 1797951600, "data": [_item(**changes)]})[
        "AT1420"
    ]


class TestPosition(unittest.TestCase):
    """Published pixel positions against the real location of the town."""

    def test_towns_in_every_corner_land_where_they_are(self) -> None:
        towns = {
            "Bregenz": (23, 195, 47.503, 9.747),
            "Innsbruck": (167, 232, 47.263, 11.395),
            "Lienz": (290, 289, 46.829, 12.769),
            "Linz": (425, 96, 48.306, 14.286),
            "Graz": (531, 257, 47.067, 15.442),
            "Laa an der Thaya": (607, 38, 48.720, 16.386),
            "Bad Radkersburg": (582, 303, 46.688, 15.988),
            "Wien": (609, 104, 48.211, 16.390),
        }
        for town, (x, y, latitude, longitude) in towns.items():
            with self.subTest(town=town):
                position = radiation.pixel_to_wgs84(x, y)
                assert position is not None
                self.assertLess(
                    api.distance_km(latitude, longitude, *position), 5.0
                )

    def test_a_position_outside_austria_is_dropped(self) -> None:
        self.assertIsNone(radiation.pixel_to_wgs84(3000, 2000))


class TestParse(unittest.TestCase):
    """The answer of the interface."""

    def test_a_station_is_read(self) -> None:
        station = _parse_one()
        self.assertEqual(station.name, "Graz ZAMG")
        self.assertEqual(station.value, 92.0)
        self.assertEqual(station.measured_at, datetime(2026, 12, 22, 15, tzinfo=UTC))

    def test_a_station_without_a_value_is_kept(self) -> None:
        for raw in (None, "", "n/a", 0, -1, True):
            with self.subTest(raw=raw):
                self.assertIsNone(_parse_one(messwert=raw).value)

    def test_missing_pixels_only_cost_the_position(self) -> None:
        station = _parse_one(koordinatenX=None)
        self.assertIsNone(station.latitude)
        self.assertEqual(station.value, 92.0)

    def test_a_broken_station_does_not_take_the_others_down(self) -> None:
        stations = radiation.parse_stations(
            {"time": None, "data": [None, {"name": "x"}, _item()]}
        )
        self.assertEqual(list(stations), ["AT1420"])
        self.assertIsNone(stations["AT1420"].measured_at)

    def test_an_unknown_shape_is_an_error(self) -> None:
        for payload in (None, [], {}, {"data": {}}, "x"):
            with self.subTest(payload=payload):
                with self.assertRaises(api.AustrianAirQualityApiError):
                    radiation.parse_stations(payload)


class TestAge(unittest.TestCase):
    """A reading only counts as current while the source keeps up."""

    def test_the_limit(self) -> None:
        station = _parse_one()
        for age, current in (
            (timedelta(minutes=-5), True),
            (timedelta(hours=2), True),
            (radiation.MAX_READING_AGE, True),
            (radiation.MAX_READING_AGE + timedelta(seconds=1), False),
            (timedelta(days=3), False),
        ):
            with self.subTest(age=age):
                self.assertIs(station.is_current(station.measured_at + age), current)

    def test_no_value_is_never_current(self) -> None:
        station = _parse_one(messwert=None)
        self.assertFalse(station.is_current(station.measured_at))

    def test_an_unknown_time_does_not_hide_the_value(self) -> None:
        station = radiation.parse_stations({"data": [_item()]})["AT1420"]
        self.assertTrue(station.is_current(datetime(2026, 12, 22, tzinfo=UTC)))


if __name__ == "__main__":
    unittest.main()
