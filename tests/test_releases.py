"""Unit tests for the release announcement posting window."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime

from bot.services import releases as release_service


class _Recorder(release_service.ReleaseService):
    def __init__(self) -> None:
        super().__init__(guild_id=1)
        self.monthly = 0
        self.daily = 0

    async def _maybe_post_monthly(self, guild, channel, client, today) -> None:
        self.monthly += 1

    async def _due_releases(self, today):
        return []

    async def _post_daily(self, guild, channel, client, books) -> int:
        self.daily += 1
        return 1


class PostDueTests(unittest.TestCase):
    # The reset is 06:00 UTC.
    def _run(self, now: datetime) -> tuple[_Recorder, int]:
        service = _Recorder()
        posted = asyncio.run(service.post_due(None, None, None, now=now))
        return service, posted

    def test_monthly_overview_goes_out_at_the_reset(self) -> None:
        service, posted = self._run(datetime(2026, 10, 20, 6, 0))
        self.assertEqual((service.monthly, service.daily, posted), (1, 0, 0))

    def test_daily_releases_wait_an_hour_after_the_reset(self) -> None:
        service, posted = self._run(datetime(2026, 10, 20, 6, 59))
        self.assertEqual(service.daily, 0)
        service, posted = self._run(datetime(2026, 10, 20, 7, 0))
        self.assertEqual((service.daily, posted), (1, 1))


if __name__ == "__main__":
    unittest.main()
