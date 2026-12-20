"""Job schedules: parse `daily 07:00`-style strings, compute the next and previous runs, and
map them to launchd's calendar and systemd's."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from tlon import AgentError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GROUPS = {"daily": DAYS, "weekdays": DAYS[:5], "weekends": DAYS[5:]}
PATTERN = re.compile(r"^\s*([a-z,]+)\s+(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class Schedule:
    days: tuple[str, ...]  # subset of DAYS, in week order
    hour: int
    minute: int

    def launchd(self) -> dict | list[dict]:
        """StartCalendarInterval: one entry for every day, else one per weekday (Sunday = 0)."""
        if self.days == DAYS:
            return {"Hour": self.hour, "Minute": self.minute}
        return [{"Weekday": (DAYS.index(d) + 1) % 7, "Hour": self.hour, "Minute": self.minute}
                for d in self.days]

    def systemd(self) -> str:
        """OnCalendar: `*-*-* 07:00:00`, or with weekdays first (`Mon,Thu *-*-* 18:00:00`)."""
        when = f"*-*-* {self.hour:02d}:{self.minute:02d}:00"
        if self.days == DAYS:
            return when
        return ",".join(d.capitalize() for d in self.days) + " " + when

    def next_run(self, after: datetime) -> datetime:
        """The next local time strictly after `after` (a naive or aware local datetime)."""
        start = after.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        for offset in range(8):
            when = start + timedelta(days=offset)
            if when > after and DAYS[when.weekday()] in self.days:
                return when
        raise AssertionError("unreachable: every schedule has at least one day")

    def previous_run(self, before: datetime) -> datetime:
        """The latest local time at or before `before` (a naive or aware local datetime)."""
        start = before.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        for offset in range(8):
            when = start - timedelta(days=offset)
            if when <= before and DAYS[when.weekday()] in self.days:
                return when
        raise AssertionError("unreachable: every schedule has at least one day")


def parse(text: str) -> Schedule:
    """`daily 07:00`, `weekdays 09:30`, `weekends 10:00`, `mon 09:00`, `mon,thu 18:00`."""
    match = PATTERN.match(text.lower())
    if not match:
        raise AgentError(f"invalid schedule {text!r}; use e.g. 'daily 07:00' or 'mon,thu 18:00'")
    words, hour, minute = match.group(1), int(match.group(2)), int(match.group(3))
    if hour > 23 or minute > 59:
        raise AgentError(f"invalid time in schedule {text!r}")
    if words in GROUPS:
        days = GROUPS[words]
    else:
        picked = words.split(",")
        unknown = [d for d in picked if d not in DAYS]
        if unknown or not picked:
            raise AgentError(f"invalid day in schedule {text!r}; use mon..sun, daily, weekdays")
        days = tuple(d for d in DAYS if d in picked)
    return Schedule(days, hour, minute)
