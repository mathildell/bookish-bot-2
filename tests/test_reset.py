"""Unit tests for the bot-wide daily reset clock."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from bot.services.reset import ResetClock


class ResetClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ResetClock(hour=6)

    def test_day_is_labelled_by_the_date_it_starts_on(self) -> None:
        self.assertEqual(
            self.clock.day_of(datetime(2026, 10, 19, 5, 59)), date(2026, 10, 18)
        )
        self.assertEqual(
            self.clock.day_of(datetime(2026, 10, 19, 6, 0)), date(2026, 10, 19)
        )
        self.assertEqual(
            self.clock.day_of(datetime(2026, 10, 19, 23, 59)), date(2026, 10, 19)
        )

    def test_start_of(self) -> None:
        self.assertEqual(
            self.clock.start_of(date(2026, 10, 19)), datetime(2026, 10, 19, 6)
        )

    def test_next_reset(self) -> None:
        self.assertEqual(
            self.clock.next_reset(datetime(2026, 10, 19, 12)),
            datetime(2026, 10, 20, 6),
        )
        self.assertEqual(
            self.clock.next_reset(datetime(2026, 10, 19, 3)),
            datetime(2026, 10, 19, 6),
        )

    def test_reset_hour_window(self) -> None:
        self.assertTrue(self.clock.in_reset_hour(datetime(2026, 10, 19, 6, 30)))
        self.assertFalse(self.clock.in_reset_hour(datetime(2026, 10, 19, 7)))
        self.assertFalse(self.clock.in_reset_hour(datetime(2026, 10, 19, 5, 59)))

    def test_midnight_reset_is_the_utc_date(self) -> None:
        clock = ResetClock(hour=0)
        self.assertEqual(
            clock.day_of(datetime(2026, 10, 19, 23, 59)), date(2026, 10, 19)
        )
        self.assertEqual(
            clock.start_of(date(2026, 10, 19)), datetime(2026, 10, 19)
        )


if __name__ == "__main__":
    unittest.main()
