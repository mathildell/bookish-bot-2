"""The bot-wide daily reset.

Every "day" the bot cares about (weekly XP rollover, release announcements,
the bi-weekly theme) starts at the same UTC hour, so the schedule is identical
for everyone. A *reset day* is labelled by the UTC date it starts on: with a
06:00 reset, Monday's reset day runs from Monday 06:00 to Tuesday 06:00 UTC.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

DEFAULT_RESET_HOUR = 6

# How long after the reset the day's release announcements are posted.
RELEASE_ANNOUNCEMENT_DELAY = timedelta(hours=1)


def utcnow() -> datetime:
    """Naive UTC timestamp, matching the naive DATETIME columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ResetClock:
    """Maps instants (naive UTC) to reset days and back."""

    def __init__(self, hour: int = DEFAULT_RESET_HOUR) -> None:
        self.hour = hour

    def day_of(self, now: datetime) -> date:
        """The reset day that contains ``now``."""
        return (now - timedelta(hours=self.hour)).date()

    def today(self) -> date:
        return self.day_of(utcnow())

    def start_of(self, day: date) -> datetime:
        """The instant (naive UTC) the reset day ``day`` begins."""
        return datetime.combine(day, time()) + timedelta(hours=self.hour)

    def next_reset(self, now: datetime | None = None) -> datetime:
        """The next instant (naive UTC) a reset day begins."""
        now = now or utcnow()
        return self.start_of(self.day_of(now) + timedelta(days=1))

    def in_reset_hour(self, now: datetime) -> bool:
        """Whether ``now`` falls in the hour the reset day just began."""
        start = self.start_of(self.day_of(now))
        return start <= now < start + timedelta(hours=1)


clock = ResetClock()
