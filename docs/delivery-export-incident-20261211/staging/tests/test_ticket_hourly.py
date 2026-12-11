from datetime import datetime, timezone
import unittest

from sdd_data.ticket_hourly import VIETNAM, run_budget


class TicketHourlyTests(unittest.TestCase):
    def at(self, hour, minute=0, second=0):
        return datetime(2026, 12, 7, hour, minute, second, tzinfo=VIETNAM)

    def test_daily_window(self):
        self.assertEqual(run_budget(self.at(5, 59, 59)), 0)
        for hour in range(6, 22):
            self.assertEqual(run_budget(self.at(hour)), 3300)
        self.assertEqual(run_budget(self.at(22)), 0)
        self.assertEqual(run_budget(self.at(23, 59)), 0)

    def test_late_run_must_finish_before_cutoff(self):
        self.assertEqual(run_budget(self.at(21, 59, 30)), 30)
        self.assertEqual(run_budget(self.at(21, 30)), 1800)

    def test_window_is_vietnam_time(self):
        self.assertEqual(run_budget(datetime(2026, 12, 7, 23, tzinfo=timezone.utc)), 3300)
        self.assertEqual(run_budget(datetime(2026, 12, 7, 15, tzinfo=timezone.utc)), 0)


if __name__ == "__main__":
    unittest.main()
