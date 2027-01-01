"""Instant and time-zone validation shared by domain records."""

from __future__ import annotations

import errno
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def aware_utc(value: datetime, subject: str) -> datetime:
    """Normalise an aware instant to UTC; a naive one is a programming error."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{subject} must be aware")
    return value.astimezone(UTC)


def known_zone(name: str) -> ZoneInfo | None:
    """The zone an IANA name refers to, or none when it names no zone.

    ``ZoneInfo`` reports an unknown name three ways: ``ZoneInfoNotFoundError``,
    ``ValueError`` for a malformed key or a file that holds no zone data, and
    ``OSError`` for a region directory of the zone database (``America``) or a
    name too long to be a file name. All of them mean the same thing to a
    caller validating input. Any other ``OSError`` is a fault reading the zone
    database, not a verdict on the name, and still propagates.
    """

    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    except OSError as exc:
        if isinstance(exc, (IsADirectoryError, NotADirectoryError)) or (
            exc.errno == errno.ENAMETOOLONG
        ):
            return None
        raise
