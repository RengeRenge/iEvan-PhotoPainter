import unittest
from datetime import datetime, time

from photoframe.schedule import is_quiet, next_refresh_at, parse_hhmm, previous_refresh_at


class ScheduleTest(unittest.TestCase):
    def test_parse_hhmm(self):
        self.assertEqual(parse_hhmm("23:00"), time(23, 0))
        self.assertEqual(parse_hhmm("07:05"), time(7, 5))
        for bad in ("24:00", "12:60", "abc", "7", ""):
            with self.assertRaises(ValueError):
                parse_hhmm(bad)

    def test_is_quiet_wraps_midnight(self):
        for hour, minute in ((23, 0), (23, 30), (0, 0), (4, 0), (6, 59)):
            self.assertTrue(is_quiet(datetime(2026, 12, 17, hour, minute), "23:00", "07:00"))
        for hour, minute in ((22, 59), (7, 0), (12, 0), (20, 0)):
            self.assertFalse(is_quiet(datetime(2026, 12, 17, hour, minute), "23:00", "07:00"))

    def test_is_quiet_same_day(self):
        self.assertTrue(is_quiet(datetime(2026, 12, 17, 13, 0), "13:00", "15:00"))
        self.assertTrue(is_quiet(datetime(2026, 12, 17, 14, 59), "13:00", "15:00"))
        self.assertFalse(is_quiet(datetime(2026, 12, 17, 15, 0), "13:00", "15:00"))
        self.assertFalse(is_quiet(datetime(2026, 12, 17, 12, 59), "13:00", "15:00"))

    def test_equal_start_end_means_no_quiet(self):
        self.assertFalse(is_quiet(datetime(2026, 12, 17, 12, 0), "00:00", "00:00"))

    def test_next_refresh_basic_grid(self):
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 12, 34)), datetime(2026, 12, 17, 16, 0)
        )
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 15, 59, 59)), datetime(2026, 12, 17, 16, 0)
        )
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 16, 0)), datetime(2026, 12, 17, 20, 0)
        )
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 7, 30)), datetime(2026, 12, 17, 8, 0)
        )

    def test_next_refresh_skips_quiet_triggers(self):
        # 20:00 之后下一个触发点是 00:00（静音跳过）→ 04:00（静音跳过）→ 08:00
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 20, 0)), datetime(2026, 12, 18, 8, 0)
        )
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 23, 30)), datetime(2026, 12, 18, 8, 0)
        )
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 0, 30)), datetime(2026, 12, 17, 8, 0)
        )

    def test_next_refresh_custom_interval(self):
        self.assertEqual(
            next_refresh_at(datetime(2026, 12, 17, 6, 30), interval_hours=6),
            datetime(2026, 12, 17, 12, 0),
        )
        with self.assertRaises(ValueError):
            next_refresh_at(datetime(2026, 12, 17, 6, 30), interval_hours=0)

    def test_previous_refresh_at_grid_and_quiet(self):
        self.assertEqual(
            previous_refresh_at(datetime(2026, 12, 17, 15, 59, 59)), datetime(2026, 12, 17, 12, 0)
        )
        self.assertEqual(
            previous_refresh_at(datetime(2026, 12, 17, 16, 0)), datetime(2026, 12, 17, 16, 0)
        )
        # 07:30 往前：当天 04:00 静音 → 前一天 20:00
        self.assertEqual(
            previous_refresh_at(datetime(2026, 12, 18, 7, 30)), datetime(2026, 12, 17, 20, 0)
        )
        self.assertEqual(
            previous_refresh_at(datetime(2026, 12, 18, 7, 30), interval_hours=1),
            datetime(2026, 12, 18, 7, 0),
        )


if __name__ == "__main__":
    unittest.main()
