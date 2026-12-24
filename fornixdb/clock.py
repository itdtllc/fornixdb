"""The clock a store is written by. Times are kept as local wall-clock time
without a zone, so every computer that shares memories should be on the same
one. A server often is not (a rented one mostly runs on UTC): FORNIXDB_TIMEZONE,
or `serve --timezone`, gives it its owner's zone, and "tomorrow at 9" then means
the owner's 9. Without the setting the computer's own zone counts, as always."""
from __future__ import annotations

import os
from datetime import datetime

ENV = "FORNIXDB_TIMEZONE"
_zones: dict = {}


class ClockError(ValueError):
    """The zone setting names no zone this computer knows."""


def zone():
    """The zone set for this process, or None: the computer's own."""
    name = (os.environ.get(ENV) or "").strip()
    if not name:
        return None
    if name not in _zones:
        import zoneinfo
        try:
            _zones[name] = zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError) as e:
            raise ClockError(
                f"{ENV} is '{name}', which this computer does not know. Use a name such as "
                "America/Chicago" + ("; on Windows the list of zones is a package: "
                                     "`pip install tzdata`" if os.name == "nt" else "")) from e
    return _zones[name]


def now() -> datetime:
    """The time now as it is stored: wall-clock time, no zone on it."""
    z = zone()
    return datetime.now(z).replace(tzinfo=None) if z else datetime.now()


def offset_minutes() -> int:
    """How far this clock is ahead of UTC now."""
    return round((datetime.now(zone()) if zone() else
                  datetime.now().astimezone()).utcoffset().total_seconds() / 60)


def offset_text(minutes: int | None = None, at: datetime | None = None) -> str:
    """UTC-06:00. `at`: as it will be at that stored time (summer time counts)."""
    if minutes is None:
        z = zone()
        t = (at or now()).replace(tzinfo=z) if z else (at or now()).astimezone()
        minutes = round(t.utcoffset().total_seconds() / 60)
    return f"UTC{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
