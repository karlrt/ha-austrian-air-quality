"""Unit tests for how long a reading counts.

Like ``eaqi``, ``freshness`` has no Home Assistant imports, so these run
against a plain Python interpreter:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

_PACKAGE = "austrian_air_quality_under_test"
_SOURCE = (
    Path(__file__).resolve().parents[1] / "custom_components" / "austrian_air_quality"
)

if _PACKAGE not in sys.modules:
    _stand_in = types.ModuleType(_PACKAGE)
    _stand_in.__path__ = [str(_SOURCE)]  # type: ignore[attr-defined]
    sys.modules[_PACKAGE] = _stand_in

freshness = importlib.import_module(f"{_PACKAGE}.freshness")

CET = timezone(timedelta(hours=1))


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A moment in December 2026, in the time of the source."""
    return datetime(2026, 12, day, hour, minute, tzinfo=CET)


@dataclass
class Reading:
    """The two fields of a measurement that matter here."""

    value: float
    measured_at: datetime | None


@dataclass
class Station:
    """A station, reduced to its readings."""

    measurements: dict = field(default_factory=dict)


NOON = at(15, 12)


class TestIsCurrent(unittest.TestCase):
    """The age limits."""

    def test_a_current_value_lasts_three_hours(self) -> None:
        self.assertTrue(freshness.is_current("pm10", at(15, 9), NOON))
        self.assertFalse(freshness.is_current("pm10", at(15, 8, 59), NOON))

    def test_a_daily_mean_lasts_until_the_next_one_is_overdue(self) -> None:
        stamp = at(15, 0)
        self.assertTrue(freshness.is_current("pm10_daily", stamp, at(15, 23, 59)))
        self.assertTrue(freshness.is_current("pm10_daily", stamp, at(16, 3)))
        self.assertFalse(freshness.is_current("pm10_daily", stamp, at(16, 3, 1)))

    def test_an_unknown_age_is_not_a_high_one(self) -> None:
        self.assertTrue(freshness.is_current("pm10", None, NOON))


class TestMerged(unittest.TestCase):
    """What a station is left with after a cycle."""

    def values(self, previous, fetched, asked=("pm10",), now=NOON):
        merged = freshness.merged(
            previous and Station(previous), fetched and Station(fetched), asked, now
        )
        return merged and {
            key: reading.value for key, reading in merged.measurements.items()
        }

    def test_a_new_reading_replaces_the_old_one(self) -> None:
        self.assertEqual(
            self.values(
                {"pm10": Reading(1, at(15, 11))}, {"pm10": Reading(2, at(15, 11, 30))}
            ),
            {"pm10": 2},
        )

    def test_without_a_new_reading_the_old_one_stays(self) -> None:
        self.assertEqual(
            self.values({"pm10": Reading(1, at(15, 11))}, None), {"pm10": 1}
        )

    def test_an_older_reading_does_not_replace_a_newer_one(self) -> None:
        self.assertEqual(
            self.values(
                {"pm10": Reading(1, at(15, 11))}, {"pm10": Reading(2, at(15, 10))}
            ),
            {"pm10": 1},
        )

    def test_a_correction_of_the_same_reading_is_taken_over(self) -> None:
        self.assertEqual(
            self.values(
                {"pm10": Reading(1, at(15, 11))}, {"pm10": Reading(2, at(15, 11))}
            ),
            {"pm10": 2},
        )

    def test_each_reading_ages_on_its_own(self) -> None:
        self.assertEqual(
            self.values(
                {"o3": Reading(1, at(15, 8)), "no2": Reading(2, at(15, 10))},
                {"pm10": Reading(3, at(15, 11, 30))},
            ),
            {"no2": 2, "pm10": 3},
        )

    def test_nothing_current_is_nothing(self) -> None:
        self.assertIsNone(self.values(None, None))
        self.assertIsNone(self.values(None, {"pm10": Reading(1, at(15, 8))}))
        self.assertIsNone(self.values({"pm10": Reading(1, at(15, 8))}, None))

    def test_a_reading_without_a_time_does_not_outlive_the_next_answer(self) -> None:
        undated = {"pm10": Reading(1, None)}
        self.assertEqual(self.values(None, undated), {"pm10": 1})
        self.assertIsNone(self.values(undated, None))
        # Not asked for in this cycle, so there is no answer that contradicts it.
        self.assertEqual(self.values(undated, None, asked=("no2",)), {"pm10": 1})

    def test_the_stations_handed_in_stay_as_they_are(self) -> None:
        previous = Station({"pm10": Reading(1, at(15, 8))})
        freshness.merged(previous, None, ("pm10",), NOON)
        self.assertIn("pm10", previous.measurements)


class TestDailyIsDue(unittest.TestCase):
    """When a daily mean is worth a request."""

    def test_nothing_to_ask_for_once_it_is_in(self) -> None:
        self.assertFalse(freshness.daily_is_due(at(15, 0), at(15, 0, 29), NOON))

    def test_midnight_makes_it_due_again(self) -> None:
        self.assertTrue(freshness.daily_is_due(at(15, 0), at(15, 0, 29), at(16, 0, 1)))

    def test_the_day_is_a_cet_day_whatever_the_clock_says(self) -> None:
        # 23:30 UTC is 00:30 CET of the following day.
        now = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc)
        self.assertTrue(freshness.daily_is_due(at(15, 0), at(15, 0, 29), now))
        self.assertFalse(freshness.daily_is_due(at(16, 0), None, now))

    def test_the_first_time_it_is_always_due(self) -> None:
        self.assertTrue(freshness.daily_is_due(None, None, NOON))

    def test_right_after_midnight_every_cycle_asks(self) -> None:
        self.assertTrue(freshness.daily_is_due(at(15, 0), at(16, 2), at(16, 2, 30)))

    def test_later_on_a_missing_one_is_asked_for_every_three_hours(self) -> None:
        self.assertFalse(freshness.daily_is_due(None, at(15, 9, 30), NOON))
        self.assertTrue(freshness.daily_is_due(None, at(15, 9), NOON))
        # A cycle that comes a moment early is not put off by another half hour.
        self.assertTrue(freshness.daily_is_due(None, at(15, 9, 1), NOON))

    def test_a_station_without_daily_means_costs_little(self) -> None:
        asked_at, asked = None, 0
        for slot in range(48):
            now = at(15, 0, 5) + timedelta(minutes=30 * slot)
            if freshness.daily_is_due(None, asked_at, now):
                asked_at, asked = now, asked + 1
        self.assertLessEqual(asked, 13)


if __name__ == "__main__":
    unittest.main()
