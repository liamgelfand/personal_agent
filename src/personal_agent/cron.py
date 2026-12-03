"""Five-field cron expressions ("minute hour day-of-month month day-of-week"), in local time.

Supports `*`, numbers, ranges (`1-5`), steps (`*/15`, `1-30/5`), lists (`1,15`), and Sunday as 0 or 7.
As in cron, when both day-of-month and day-of-week are restricted, either one matching is enough.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

# (lowest, highest) for each field
FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
NAMES = ("minute", "hour", "day of month", "month", "day of week")


def _parse_field(text: str, low: int, high: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        spec, _, step_text = part.partition("/")
        try:
            step = int(step_text) if step_text else 1
            if spec == "*":
                start, end = low, high
            elif "-" in spec:
                start, end = (int(x) for x in spec.split("-", 1))
            else:
                start = end = int(spec)
        except ValueError:
            raise ValueError(f"cron {name}: cannot read {part!r}") from None
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"cron {name}: {part!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    any_day: bool  # day of month is *
    any_weekday: bool  # day of week is *

    @classmethod
    def parse(cls, expression: str) -> Cron:
        parts = expression.split()
        if len(parts) != 5:
            raise ValueError(f"cron needs 5 fields (minute hour day month weekday), got {expression!r}")
        fields = [_parse_field(p, low, high, name) for p, (low, high), name in zip(parts, FIELDS, NAMES, strict=True)]
        weekdays = frozenset(d % 7 for d in fields[4])
        return cls(*fields[:4], weekdays, parts[2] == "*", parts[4] == "*")

    def matches(self, when: datetime) -> bool:
        if when.minute not in self.minutes or when.hour not in self.hours or when.month not in self.months:
            return False
        day = when.day in self.days
        weekday = (when.isoweekday() % 7) in self.weekdays
        if self.any_day or self.any_weekday:
            return day and weekday
        return day or weekday

    def last_due(self, now: datetime, within: timedelta) -> datetime | None:
        """The latest minute at or before `now` (and no further back than `within`) the expression matches."""
        when = now.replace(second=0, microsecond=0)
        earliest = when - within
        while when >= earliest:
            if self.matches(when):
                return when
            when -= timedelta(minutes=1)
        return None

    def next_due(self, now: datetime, within: timedelta = timedelta(days=32)) -> datetime | None:
        """The first minute after `now` the expression matches, if any within `within` (by default a month:
        a minute-by-minute search, and enough for showing when a schedule runs next)."""
        when = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        latest = now + within
        while when <= latest:
            if self.matches(when):
                return when
            when += timedelta(minutes=1)
        return None
