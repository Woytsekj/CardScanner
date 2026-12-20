"""Small, dependency-light helpers for temporal card-boundary tracking."""

import math

import numpy as np


def _polygon_area(points):
    points = np.asarray(points, dtype=np.float32)
    if points.shape != (4, 2) or not np.isfinite(points).all():
        return 0.0
    x = points[:, 0]
    y = points[:, 1]
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) * 0.5


def candidate_continuity(candidate_points, previous_points, frame_diagonal):
    """Return a 0..1 preference for geometry near the previously tracked card."""
    if previous_points is None:
        return 0.0

    candidate = np.asarray(candidate_points, dtype=np.float32)
    previous = np.asarray(previous_points, dtype=np.float32)
    if (
        candidate.shape != (4, 2)
        or previous.shape != (4, 2)
        or not np.isfinite(candidate).all()
        or not np.isfinite(previous).all()
    ):
        return 0.0

    diagonal = max(1.0, float(frame_diagonal))
    center_distance = float(
        np.linalg.norm(candidate.mean(axis=0) - previous.mean(axis=0))
    ) / diagonal
    center_similarity = max(0.0, 1.0 - center_distance / 0.14)

    candidate_area = _polygon_area(candidate)
    previous_area = _polygon_area(previous)
    if candidate_area <= 1.0 or previous_area <= 1.0:
        area_similarity = 0.0
    else:
        area_ratio = candidate_area / previous_area
        area_similarity = math.exp(-abs(math.log(area_ratio)) * 1.25)

    return 0.72 * center_similarity + 0.28 * area_similarity


def smooth_corners(
    previous_points,
    current_points,
    frame_diagonal,
    *,
    alpha=0.30,
    max_center_shift=0.045,
    min_area_ratio=0.65,
    max_area_ratio=1.55,
):
    """Damp small detector jitter while allowing real card movement/reacquisition."""
    current = np.asarray(current_points, dtype=np.float32)
    if current.shape != (4, 2) or not np.isfinite(current).all():
        return current.copy()
    if previous_points is None:
        return current.copy()

    previous = np.asarray(previous_points, dtype=np.float32)
    if previous.shape != (4, 2) or not np.isfinite(previous).all():
        return current.copy()

    diagonal = max(1.0, float(frame_diagonal))
    center_shift = float(
        np.linalg.norm(current.mean(axis=0) - previous.mean(axis=0))
    ) / diagonal
    if center_shift > max_center_shift:
        return current.copy()

    previous_area = _polygon_area(previous)
    current_area = _polygon_area(current)
    if previous_area <= 1.0 or current_area <= 1.0:
        return current.copy()

    area_ratio = current_area / previous_area
    if not min_area_ratio <= area_ratio <= max_area_ratio:
        return current.copy()

    blend = min(1.0, max(0.0, float(alpha)))
    return previous * (1.0 - blend) + current * blend
