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


def select_outer_card_candidate(
    candidates,
    inner_candidate,
    frame_diagonal,
    *,
    min_scale=1.04,
    max_scale=1.38,
    expected_scale=1.17,
    max_center_distance=0.025,
    max_score_drop=0.36,
):
    """Find a physical card boundary just outside an attractive inner border.

    Card art frames and text panels can form strong, card-shaped inner
    rectangles. Prefer a nearby, slightly larger rectangle that fully contains
    that candidate, while rejecting much larger scanner/tray boundaries.
    """
    if not isinstance(inner_candidate, dict):
        return None

    inner = np.asarray(inner_candidate.get("pts"), dtype=np.float32)
    if inner.shape != (4, 2) or not np.isfinite(inner).all():
        return None

    inner_min = inner.min(axis=0)
    inner_max = inner.max(axis=0)
    inner_size = inner_max - inner_min
    if np.any(inner_size <= 1.0):
        return None

    inner_center = (inner_min + inner_max) * 0.5
    inner_area = float(inner_size[0] * inner_size[1])
    inner_aspect = float(inner_size[0] / inner_size[1])
    diagonal = max(1.0, float(frame_diagonal))

    possible = []
    for candidate in candidates or []:
        if candidate is inner_candidate:
            continue
        outer = np.asarray(candidate.get("pts"), dtype=np.float32)
        if outer.shape != (4, 2) or not np.isfinite(outer).all():
            continue

        outer_min = outer.min(axis=0)
        outer_max = outer.max(axis=0)
        outer_size = outer_max - outer_min
        if np.any(outer_size <= 1.0):
            continue

        scale_x = float(outer_size[0] / inner_size[0])
        scale_y = float(outer_size[1] / inner_size[1])
        if not (min_scale <= scale_x <= max_scale):
            continue
        if not (min_scale <= scale_y <= max_scale):
            continue

        # The larger rectangle must actually surround all four corners of the
        # inner card-like rectangle, not merely share a similar center.
        if np.any(outer_min > inner_min + 1.0) or np.any(outer_max < inner_max - 1.0):
            continue

        outer_center = (outer_min + outer_max) * 0.5
        center_distance = float(
            np.linalg.norm(outer_center - inner_center)
        ) / diagonal
        if center_distance > max_center_distance:
            continue

        outer_area = float(outer_size[0] * outer_size[1])
        area_ratio = outer_area / max(inner_area, 1.0)
        if not (1.10 <= area_ratio <= max_scale * max_scale):
            continue

        outer_aspect = float(outer_size[0] / outer_size[1])
        if abs(outer_aspect - inner_aspect) > 0.075:
            continue

        inner_score = float(inner_candidate.get("score", 0.0))
        outer_score = float(candidate.get("score", 0.0))
        if outer_score < inner_score - max_score_drop:
            continue

        scale_penalty = (
            abs(math.log(scale_x / expected_scale))
            + abs(math.log(scale_y / expected_scale))
        )
        center_penalty = center_distance / max(max_center_distance, 1e-6)
        # Prefer the expected physical-card expansion, then use actual edge
        # evidence to distinguish candidates with similar geometry.
        quality = (
            1.0
            - min(1.0, scale_penalty / 0.55) * 0.65
            - min(1.0, center_penalty) * 0.20
            + max(0.0, min(1.0, outer_score)) * 0.15
        )
        possible.append((quality, candidate, scale_x, scale_y, area_ratio))

    if not possible:
        return None

    _quality, selected, scale_x, scale_y, area_ratio = max(
        possible, key=lambda item: item[0]
    )
    result = dict(selected)
    result["boundary_expanded"] = True
    result["boundary_scale_x"] = scale_x
    result["boundary_scale_y"] = scale_y
    result["boundary_area_ratio"] = area_ratio
    return result


def order_portrait_quad(points):
    """Order rectangle corners TL, TR, BR, BL using edge lengths, not point y.

    Sorting all four vertices by y fails when a card is tilted: a bottom corner
    can be higher than the opposite top corner. The shortest opposite edge pair
    is the card's top/bottom pair; the remaining edges are its long sides.
    """
    pts = np.asarray(points, dtype=np.float32).reshape(-1, 2)
    if pts.shape != (4, 2) or not np.isfinite(pts).all():
        return None

    center = pts.mean(axis=0)
    angles = np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0])
    cyclic = pts[np.argsort(angles, kind="stable")]

    lengths = np.linalg.norm(np.roll(cyclic, -1, axis=0) - cyclic, axis=1)
    pair_02 = float(lengths[0] + lengths[2])
    pair_13 = float(lengths[1] + lengths[3])

    if pair_02 <= pair_13:
        short_edges = [
            (cyclic[0], cyclic[1]),
            (cyclic[2], cyclic[3]),
        ]
    else:
        short_edges = [
            (cyclic[1], cyclic[2]),
            (cyclic[3], cyclic[0]),
        ]

    # The top edge is the opposite short edge whose midpoint is higher in the
    # image. Sort each edge's endpoints left-to-right for a portrait warp.
    short_edges.sort(key=lambda edge: float((edge[0][1] + edge[1][1]) * 0.5))
    top = np.asarray(short_edges[0], dtype=np.float32)
    bottom = np.asarray(short_edges[1], dtype=np.float32)
    top = top[np.argsort(top[:, 0], kind="stable")]
    bottom = bottom[np.argsort(bottom[:, 0], kind="stable")]

    ordered = np.asarray(
        [top[0], top[1], bottom[1], bottom[0]], dtype=np.float32
    )
    top_width = float(np.linalg.norm(ordered[1] - ordered[0]))
    bottom_width = float(np.linalg.norm(ordered[2] - ordered[3]))
    left_height = float(np.linalg.norm(ordered[3] - ordered[0]))
    right_height = float(np.linalg.norm(ordered[2] - ordered[1]))
    width = (top_width + bottom_width) * 0.5
    height = (left_height + right_height) * 0.5
    aspect = width / max(height, 1.0)

    if not (0.52 <= aspect <= 0.92):
        return None

    # Guard against bow-tie ordering after a highly skewed perspective.
    cross = []
    for index in range(4):
        a = ordered[(index + 1) % 4] - ordered[index]
        b = ordered[(index + 2) % 4] - ordered[(index + 1) % 4]
        cross.append(float(a[0] * b[1] - a[1] * b[0]))
    if not (all(value > 0 for value in cross) or all(value < 0 for value in cross)):
        return None

    return ordered

    The common sum/difference ordering can swap a side edge with a top edge
    when a contour is slightly skewed. CardScanner's input is portrait, so
    identify the top and bottom pairs by vertical position, then order each
    pair left-to-right. Reject geometry that is not plausibly portrait.
    """
    pts = np.asarray(points, dtype=np.float32).reshape(-1, 2)
    if pts.shape != (4, 2) or not np.isfinite(pts).all():
        return None

    # The two upper vertices form the short top edge; the remaining two form
    # the bottom edge. This remains stable for the small rotations used by the
    # card feeder and does not depend on OpenCV's minAreaRect angle convention.
    by_y = np.argsort(pts[:, 1], kind="stable")
    top = pts[by_y[:2]]
    bottom = pts[by_y[2:]]
    top = top[np.argsort(top[:, 0], kind="stable")]
    bottom = bottom[np.argsort(bottom[:, 0], kind="stable")]

    ordered = np.asarray(
        [top[0], top[1], bottom[1], bottom[0]], dtype=np.float32
    )
    top_width = float(np.linalg.norm(ordered[1] - ordered[0]))
    bottom_width = float(np.linalg.norm(ordered[2] - ordered[3]))
    left_height = float(np.linalg.norm(ordered[3] - ordered[0]))
    right_height = float(np.linalg.norm(ordered[2] - ordered[1]))
    width = (top_width + bottom_width) * 0.5
    height = (left_height + right_height) * 0.5
    aspect = width / max(height, 1.0)

    # A normal MTG card has a portrait aspect near 0.716. Keep a generous
    # range for perspective distortion, but never allow a 90-degree flip.
    if not (0.52 <= aspect <= 0.92):
        return None

    return ordered
