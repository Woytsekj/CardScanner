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


    def test_prefers_containing_physical_boundary_over_inner_frame(self):
        from scanner_tracking import select_outer_card_candidate

        inner = {
            "pts": np.array(
                [[100, 100], [240, 100], [240, 296], [100, 296]],
                dtype=np.float32,
            ),
            "score": 0.88,
        }
        outer = {
            "pts": np.array(
                [[84, 80], [256, 80], [256, 316], [84, 316]],
                dtype=np.float32,
            ),
            "score": 0.58,
            "edge_score": 0.52,
        }
        unrelated = {
            "pts": np.array(
                [[500, 100], [660, 100], [660, 324], [500, 324]],
                dtype=np.float32,
            ),
            "score": 0.90,
        }
        selected = select_outer_card_candidate(
            [inner, outer, unrelated], inner, self.diagonal
        )
        self.assertIsNotNone(selected)
        np.testing.assert_allclose(selected["pts"], outer["pts"])
        self.assertTrue(selected["boundary_expanded"])

    def test_rejects_much_larger_tray_boundary(self):
        from scanner_tracking import select_outer_card_candidate

        inner = {
            "pts": np.array(
                [[100, 100], [240, 100], [240, 296], [100, 296]],
                dtype=np.float32,
            ),
            "score": 0.88,
        }
        tray = {
            "pts": np.array(
                [[50, 30], [290, 30], [290, 370], [50, 370]],
                dtype=np.float32,
            ),
            "score": 0.90,
        }
        self.assertIsNone(
            select_outer_card_candidate([inner, tray], inner, self.diagonal)
        )

    def test_rejects_enclosing_candidate_with_different_center(self):
        from scanner_tracking import select_outer_card_candidate

        inner = {
            "pts": np.array(
                [[100, 100], [240, 100], [240, 296], [100, 296]],
                dtype=np.float32,
            ),
            "score": 0.88,
        }
        shifted = {
            "pts": np.array(
                [[120, 80], [284, 80], [284, 312], [120, 312]],
                dtype=np.float32,
            ),
            "score": 0.88,
        }
        self.assertIsNone(
            select_outer_card_candidate([inner, shifted], inner, self.diagonal)
        )


    def test_portrait_quad_orders_unordered_points_consistently(self):
        from scanner_tracking import order_portrait_quad

        unordered = np.array(
            [[240, 296], [100, 100], [100, 296], [240, 100]],
            dtype=np.float32,
        )
        ordered = order_portrait_quad(unordered)
        np.testing.assert_allclose(
            ordered,
            np.array(
                [[100, 100], [240, 100], [240, 296], [100, 296]],
                dtype=np.float32,
            ),
        )

    def test_portrait_quad_handles_small_skew_without_swapping_axes(self):
        from scanner_tracking import order_portrait_quad

        skewed = np.array(
            [[100, 100], [220, 135], [185, 331], [65, 296]],
            dtype=np.float32,
        )
        ordered = order_portrait_quad(skewed)
        self.assertIsNotNone(ordered)
        top_width = np.linalg.norm(ordered[1] - ordered[0])
        side_height = (
            np.linalg.norm(ordered[3] - ordered[0])
            + np.linalg.norm(ordered[2] - ordered[1])
        ) / 2.0
        self.assertLess(top_width / side_height, 0.92)

    def test_portrait_quad_rejects_landscape_or_flipped_geometry(self):
        from scanner_tracking import order_portrait_quad

        landscape = np.array(
            [[100, 100], [300, 100], [300, 220], [100, 220]],
            dtype=np.float32,
        )
        self.assertIsNone(order_portrait_quad(landscape))


    def test_portrait_quad_handles_steep_tilt_without_mixing_corners(self):
        from scanner_tracking import order_portrait_quad

        # The top-right corner is lower than the bottom-left corner, so a
        # global y-sort incorrectly mixes the top and bottom edges.
        tilted = np.array(
            [[100, 49], [209, 100], [133, 265], [24, 214]],
            dtype=np.float32,
        )
        ordered = order_portrait_quad(tilted)
        self.assertIsNotNone(ordered)
        lengths = np.linalg.norm(np.roll(ordered, -1, axis=0) - ordered, axis=1)
        short_average = (lengths[0] + lengths[2]) / 2.0
        long_average = (lengths[1] + lengths[3]) / 2.0
        self.assertLess(short_average, long_average)
        self.assertAlmostEqual(short_average / long_average, 0.66, delta=0.10)


    def test_portrait_axis_accepts_upright_and_tilted_card_rectangles(self):
        from scanner_tracking import is_portrait_card_rect, portrait_axis_deviation

        self.assertTrue(is_portrait_card_rect(200, 120, -90))
        self.assertTrue(is_portrait_card_rect(200, 120, -65))
        self.assertTrue(is_portrait_card_rect(120, 200, -25))
        self.assertAlmostEqual(portrait_axis_deviation(120, 200, -25), 25.0)

    def test_portrait_axis_rejects_landscape_text_panels(self):
        from scanner_tracking import is_portrait_card_rect, portrait_axis_deviation

        # A wide horizontal panel can have either minAreaRect size ordering
        # depending on tilt sign; both must be rejected as non-card boundaries.
        self.assertFalse(is_portrait_card_rect(120, 200, -90))
        self.assertFalse(is_portrait_card_rect(120, 200, -80))
        self.assertFalse(is_portrait_card_rect(200, 120, -10))
        self.assertGreater(portrait_axis_deviation(120, 200, -90), 80.0)


    def test_composite_card_name_indexes_each_face_as_alias(self):
        from scanner_tracking import card_name_aliases

        self.assertEqual(
            card_name_aliases("Bottomless Pool // Locker Room"),
            [
                "Bottomless Pool // Locker Room",
                "Bottomless Pool",
                "Locker Room",
            ],
        )

    def test_composite_aliases_ignore_spacing_and_duplicate_faces(self):
        from scanner_tracking import card_name_aliases

        self.assertEqual(
            card_name_aliases("  Fire  //  Ice // Fire "),
            ["Fire // Ice // Fire", "Fire", "Ice"],
        )

    def test_single_face_name_has_no_extra_aliases(self):
        from scanner_tracking import card_name_aliases

        self.assertEqual(card_name_aliases("Invasion of Fiora"), ["Invasion of Fiora"])


if __name__ == "__main__":
    unittest.main()
