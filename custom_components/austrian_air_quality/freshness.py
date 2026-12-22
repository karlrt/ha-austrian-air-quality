"""How long a reading counts, and what happens when no new one arrives.

One rule covers every way a new reading can fail to turn up - a request that
failed, a source that is down, a station left out of the answer, and a source
that keeps repeating its last value: the newest reading known is shown until it
is too old, and then nothing is. What decides is the time of the measurement,
never the time of the request.

The repeating source is why the age has to be checked at all. On 2026-12-15 it
stopped receiving data from Styria at 18:00 and went on answering with that
value for 24 hours. Without a limit it passed for the current one all that
time, station index and long-term statistics included.

Like :mod:`eaqi`, :mod:`selection` and :mod:`schedule` this module has no Home
Assistant imports and can be exercised on its own.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Final

from .const import DAILY_KEYS

if TYPE_CHECKING:
    from .api import AustrianAirQualityMeasurement, AustrianAirQualityStation

# Beyond this age a reading is no longer the current one. Some provinces
# deliver in batches: measured on 2026-12-22 at 21:47, all of Vorarlberg stood
# at 20:00 while the rest of the country was at 21:30. A limit of an hour or
# two would take such stations down although nothing is wrong with them.
MAX_READING_AGE: Final = timedelta(hours=3)

# A daily mean carries the end of its day as timestamp and is the latest one
# for the 24 hours that follow. The same margin applies on top of that.
MAX_DAILY_AGE: Final = timedelta(hours=24) + MAX_READING_AGE

# The new daily means arrive shortly after midnight. Until this long after it a
# missing one is asked for in every cycle, afterwards only once per such period.
DAILY_RETRY: Final = timedelta(hours=3)

# Cycles do not hit their second exactly, and one that comes a moment early
# must not be put off by another half hour for it.
_SLACK: Final = timedelta(minutes=5)

# The days of the source are CET days, all year round.
CET: Final = timezone(timedelta(hours=1))


def is_current(key: str, measured_at: datetime | None, now: datetime) -> bool:
    """Whether a reading is recent enough to be shown.

    Without a timestamp the age is unknown rather than too high, so a reading
    that has just been fetched counts. :func:`merged` makes sure that it does
    not outlive the next answer.
    """
    if measured_at is None:
        return True
    limit = MAX_DAILY_AGE if key in DAILY_KEYS else MAX_READING_AGE
    return now - measured_at <= limit


def merged(
    previous: AustrianAirQualityStation | None,
    fetched: AustrianAirQualityStation | None,
    asked: Collection[str],
    now: datetime,
) -> AustrianAirQualityStation | None:
    """What is known about a station after a cycle, or None if nothing current.

    ``asked`` are the measurement keys this cycle tried to fetch, successfully
    or not. For each key the newer reading wins: an answer can carry an older
    one than the cycle before did, and going back in time helps nobody.
    """
    base = fetched or previous
    if base is None:
        return None

    measurements: dict[str, AustrianAirQualityMeasurement] = {}
    if previous is not None:
        measurements.update(
            (key, reading)
            for key, reading in previous.measurements.items()
            # Without a timestamp nothing would ever make it expire.
            if reading.measured_at is not None or key not in asked
        )
    if fetched is not None:
        for key, reading in fetched.measurements.items():
            known = measurements.get(key)
            if (
                known is None
                or known.measured_at is None
                or reading.measured_at is None
                or reading.measured_at >= known.measured_at
            ):
                measurements[key] = reading

    current = {
        key: reading
        for key, reading in measurements.items()
        if is_current(key, reading.measured_at, now)
    }
    return replace(base, measurements=current) if current else None


def daily_is_due(
    measured_at: datetime | None, asked_at: datetime | None, now: datetime
) -> bool:
    """Whether a daily mean is worth a request.

    It changes once a day, so once today's is in there is nothing left to ask
    for until midnight. ``measured_at`` belongs to the one at hand, if any, and
    ``asked_at`` says when the source last answered the question.

    A station that does not publish this mean at all would otherwise be asked
    for it in every cycle of every day. After an outage, on the other hand, a
    mean does arrive late - on 2026-12-17 in the afternoon - so asking never
    stops altogether.
    """
    midnight = now.astimezone(CET).replace(hour=0, minute=0, second=0, microsecond=0)
    if measured_at is not None and measured_at >= midnight:
        return False
    if asked_at is None or asked_at < midnight:
        return True
    if now < midnight + DAILY_RETRY:
        return True
    return now - asked_at >= DAILY_RETRY - _SLACK
