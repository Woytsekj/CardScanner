"""Regression tests for stable temporal card-outline tracking."""

import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner_tracking import candidate_continuity, smooth_corners


class CardTrackingTests(unittest.TestCase):
    def setUp(self):
        self.previous = np.array(
            [[100, 100], [240, 100], [240, 296], [100, 296]],
            dtype=np.float32,
        )
        self.diagonal = 1000.0

    def test_same_rectangle_has_maximum_continuity(self):
        self.assertAlmostEqual(
            candidate_continuity(self.previous, self.previous, self.diagonal),
            1.0,
            places=5,
        )

    def test_distant_candidate_loses_continuity_preference(self):
        distant = self.previous + np.array([240, 0], dtype=np.float32)
        self.assertLess(
            candidate_continuity(distant, self.previous, self.diagonal),
            0.3,
        )

    def test_candidate_with_similar_center_and_size_is_preferred(self):
        nearby = self.previous + np.array([4, -3], dtype=np.float32)
        larger = self.previous.copy()
        larger[:, 0] = (larger[:, 0] - 170) * 1.45 + 170
        larger[:, 1] = (larger[:, 1] - 198) * 1.45 + 198
        self.assertGreater(
            candidate_continuity(nearby, self.previous, self.diagonal),
            candidate_continuity(larger, self.previous, self.diagonal),
        )

    def test_small_corner_jitter_is_smoothed(self):
        current = self.previous + np.array([6, 3], dtype=np.float32)
        smoothed = smooth_corners(self.previous, current, self.diagonal)
        expected = self.previous * 0.70 + current * 0.30
        np.testing.assert_allclose(smoothed, expected)

    def test_large_card_movement_is_not_smoothed(self):
        moved = self.previous + np.array([100, 0], dtype=np.float32)
        result = smooth_corners(self.previous, moved, self.diagonal)
        np.testing.assert_allclose(result, moved)

    def test_large_size_change_is_not_smoothed(self):
        enlarged = (self.previous - [170, 198]) * 1.8 + [170, 198]
        result = smooth_corners(self.previous, enlarged, self.diagonal)
        np.testing.assert_allclose(result, enlarged)


if __name__ == "__main__":
    unittest.main()
