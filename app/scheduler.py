"""Operating schedule logic for Africa/Cairo daily monitoring window."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class ScheduleWindow:
    """Daily recurring operating window evaluated in a configured IANA timezone."""

    timezone_name: str = "Africa/Cairo"
    start_hour: int = 10
    start_minute: int = 0
    end_hour: int = 20
    end_minute: int = 0

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def start_time(self) -> time:
        return time(hour=self.start_hour, minute=self.start_minute)

    @property
    def end_time(self) -> time:
        return time(hour=self.end_hour, minute=self.end_minute)

    def _to_local(self, dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(self.tz)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=self.tz)
        return dt.astimezone(self.tz)

    def is_within_window(self, dt: datetime | None = None) -> bool:
        """Return True when dt falls within [start_time, end_time) in the configured timezone."""
        local_dt = self._to_local(dt)
        current = local_dt.timetz().replace(tzinfo=None)
        return self.start_time <= current < self.end_time

    def seconds_until_end(self, dt: datetime | None = None) -> float:
        """Seconds remaining until today's stop time (0 if outside the window)."""
        local_dt = self._to_local(dt)
        if not self.is_within_window(local_dt):
            return 0.0
        end_dt = datetime.combine(local_dt.date(), self.end_time, tzinfo=self.tz)
        return max(0.0, (end_dt - local_dt).total_seconds())

    def seconds_until_next_start(self, dt: datetime | None = None) -> float:
        """Seconds until the next window start time (0 if currently inside the window)."""
        local_dt = self._to_local(dt)
        if self.is_within_window(local_dt):
            return 0.0
        today_start = datetime.combine(local_dt.date(), self.start_time, tzinfo=self.tz)
        if local_dt < today_start:
            return (today_start - local_dt).total_seconds()
        tomorrow_start = today_start + timedelta(days=1)
        return (tomorrow_start - local_dt).total_seconds()
