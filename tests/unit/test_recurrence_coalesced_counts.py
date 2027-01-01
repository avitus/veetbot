"""Coalesced misfire counts agree with the occurrences they stand for.

scheduling.md, "Civil-time resolution": a recurrence is calculated from the
declared civil rule, and "coalesced counts use Gregorian calendar arithmetic
rather than one loop per missed occurrence". The arithmetic must therefore
equal the number of nominal instants `next_after` would have produced one at a
time, including across the daylight-saving transitions where a day is 23 or 25
hours long. Monthly and yearly counts are bound by the Milestone 20 calendar
gate; this covers the daily and weekly arms.
"""

from __future__ import annotations

from datetime import UTC, datetime, time

import pytest

from agent_core.domain.recurrence import RecurrenceCalculator
from agent_core.domain.schedules import DailyCadence, WeeklyCadence

LOS_ANGELES = "America/Los_Angeles"
# 2026-11-01 is the fall-back and 2027-03-14 the spring-forward in Los Angeles.
BEFORE_FALL_BACK = datetime(2026, 10, 20, 12, tzinfo=UTC)
BEFORE_SPRING_FORWARD = datetime(2027, 3, 2, 12, tzinfo=UTC)


def _walk(cadence: DailyCadence | WeeklyCadence, reference: datetime, steps: int) -> list[datetime]:
    instants: list[datetime] = []
    current = reference
    for _ in range(steps):
        following = RecurrenceCalculator.next_after(cadence, current)
        assert following is not None
        instants.append(following)
        current = following
    return instants


@pytest.mark.parametrize("weekdays", [(1, 3, 5), (7,), (6, 7), (1, 2, 3, 4, 5, 6, 7)])
@pytest.mark.parametrize("local_time", [time(1, 30), time(2, 30), time(9)])
@pytest.mark.parametrize("reference", [BEFORE_FALL_BACK, BEFORE_SPRING_FORWARD])
def test_a_weekly_count_equals_the_instants_it_coalesces(
    weekdays: tuple[int, ...], local_time: time, reference: datetime
) -> None:
    cadence = WeeklyCadence(local_time=local_time, weekdays=weekdays, timezone=LOS_ANGELES)
    instants = _walk(cadence, reference, 30)

    for missed in (1, 2, 3, 4, 7, 8, 15, 30):
        first, last = instants[0], instants[missed - 1]
        assert RecurrenceCalculator.count_between(cadence, first, last) == missed
    # A window that starts part-way through the week counts only what remains of it.
    assert RecurrenceCalculator.count_between(cadence, instants[1], instants[9]) == 9
    assert RecurrenceCalculator.count_between(cadence, instants[1], instants[0]) == 0


@pytest.mark.parametrize("local_time", [time(1, 30), time(2, 30), time(23, 59, 59)])
@pytest.mark.parametrize("reference", [BEFORE_FALL_BACK, BEFORE_SPRING_FORWARD])
def test_a_daily_count_equals_the_instants_it_coalesces(
    local_time: time, reference: datetime
) -> None:
    cadence = DailyCadence(local_time=local_time, timezone=LOS_ANGELES)
    instants = _walk(cadence, reference, 30)

    assert len(set(instants)) == 30
    for missed in (1, 2, 13, 30):
        assert RecurrenceCalculator.count_between(cadence, instants[0], instants[missed - 1]) == (
            missed
        )


def test_the_documented_weekly_examples() -> None:
    cadence = WeeklyCadence(local_time=time(9), weekdays=(1, 3, 5), timezone="UTC")
    monday = datetime(2026, 11, 2, 9, tzinfo=UTC)

    # Monday, Wednesday, Friday, Monday, Wednesday.
    assert (
        RecurrenceCalculator.count_between(cadence, monday, datetime(2026, 11, 11, 9, tzinfo=UTC))
        == 5
    )
    # Monday through Friday of one week.
    assert (
        RecurrenceCalculator.count_between(cadence, monday, datetime(2026, 11, 6, 9, tzinfo=UTC))
        == 3
    )
    assert RecurrenceCalculator.count_between(cadence, monday, monday) == 1
