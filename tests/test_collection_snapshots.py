"""Regression tests for daily collection snapshot coverage semantics."""

import unittest
from datetime import date

from postgres.collection_snapshots import _complete_series


class CollectionSnapshotCoverageTests(unittest.TestCase):
    def test_empty_series_is_not_complete(self):
        self.assertFalse(
            _complete_series([], start_date=date(2026, 11, 27), expected_end=date(2026, 11, 29))
        )

    def test_initial_history_does_not_claim_pre_snapshot_dates_are_missing(self):
        rows = [
            {"date": "2026-11-28"},
            {"date": "2026-11-29"},
        ]
        self.assertTrue(
            _complete_series(rows, start_date=date(2026, 11, 1), expected_end=date(2026, 11, 29))
        )

    def test_missing_date_after_history_begins_is_incomplete(self):
        rows = [
            {"date": "2026-11-27"},
            {"date": "2026-11-29"},
        ]
        self.assertFalse(
            _complete_series(rows, start_date=date(2026, 11, 27), expected_end=date(2026, 11, 29))
        )

    def test_current_day_is_not_expected_before_scheduled_capture(self):
        rows = [
            {"date": "2026-11-27"},
            {"date": "2026-11-28"},
        ]
        self.assertTrue(
            _complete_series(rows, start_date=date(2026, 11, 27), expected_end=date(2026, 11, 28))
        )


if __name__ == "__main__":
    unittest.main()
