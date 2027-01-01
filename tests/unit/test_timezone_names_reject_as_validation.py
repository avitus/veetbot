"""A name that is no IANA zone is a validation failure, whatever ZoneInfo raises.

scheduling.md ("Validation rejects ... invalid IANA zones ... Errors use the
existing envelope and stable reason codes under `schedule.*`") and the source
timezone rule of people-and-relationships.md both treat an unknown zone as
rejected input. ``ZoneInfo`` reports most unknown names with
``ZoneInfoNotFoundError`` or ``ValueError``, but a region directory of the zone
database (``America``) and a name too long for a file name raise ``OSError``.
Pydantic converts only ``ValueError`` into a validation error, so those names
used to escape every boundary that catches validation failures.
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel, ValidationError

from agent_core.domain.instants import known_zone
from agent_core.domain.people_time import SourceTimezone
from agent_core.domain.schedules import (
    DailyCadence,
    IntervalCadence,
    MonthDay,
    MonthlyCadence,
    WeeklyCadence,
    YearlyCadence,
)
from agent_core.tools.schedule_create import CadenceInputError, parse_cadence

# Region directories of the zone database, and names no file system can hold.
NOT_ZONES = (
    "America",
    "America/Argentina",
    "Etc",
    "x" * 300,
    "America/" + "x" * 300,
)


class _Dated(BaseModel):
    source_timezone: SourceTimezone = None


@pytest.mark.parametrize("name", NOT_ZONES)
def test_known_zone_answers_none_for_a_name_that_is_no_zone(name: str) -> None:
    assert known_zone(name) is None


def test_known_zone_returns_the_zone_of_an_iana_name() -> None:
    assert known_zone("Europe/London") == ZoneInfo("Europe/London")
    assert known_zone("UTC") == ZoneInfo("UTC")
    assert known_zone("Nowhere/Particular") is None
    assert known_zone("../etc/passwd") is None


@pytest.mark.parametrize("name", NOT_ZONES)
def test_every_calendar_cadence_rejects_the_name_as_a_validation_error(name: str) -> None:
    nine = time(9, 0)
    builders = (
        lambda: DailyCadence(local_time=nine, timezone=name),
        lambda: WeeklyCadence(local_time=nine, timezone=name, weekdays=(1,)),
        lambda: MonthlyCadence(local_time=nine, timezone=name, days_of_month=(1,)),
        lambda: YearlyCadence(local_time=nine, timezone=name, dates=(MonthDay(month=1, day=1),)),
        lambda: IntervalCadence(every_minutes=60, timezone=name),
    )
    for build in builders:
        with pytest.raises(ValidationError, match="timezone must be an IANA name"):
            build()


@pytest.mark.parametrize("name", NOT_ZONES)
def test_the_schedule_tool_answers_the_stable_cadence_reason(name: str) -> None:
    with pytest.raises(CadenceInputError) as refused:
        parse_cadence({"cadence": {"kind": "DAILY", "local_time": "09:00", "timezone": name}})

    assert refused.value.reason_code == "schedule.cadence_invalid"


@pytest.mark.parametrize("name", ["Asia", "America/Indiana", "Etc"])
def test_a_source_timezone_that_is_a_region_is_a_validation_error(name: str) -> None:
    with pytest.raises(ValidationError, match="known zone or a GMT offset"):
        _Dated(source_timezone=name)


def test_known_source_timezones_are_still_kept_as_written() -> None:
    assert _Dated(source_timezone="Asia/Tokyo").source_timezone == "Asia/Tokyo"
    assert _Dated(source_timezone="GMT+0530").source_timezone == "GMT+0530"
    assert DailyCadence(local_time=time(9, 0), timezone="America/New_York").timezone == (
        "America/New_York"
    )
