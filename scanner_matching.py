"""Match a photo of a card against the catalog's whole-card perceptual hashes.

The catalog stores ``imagehash.phash`` of each complete card image, so a photo
has to be reduced to the card itself (found and straightened) before hashing.
"""

from __future__ import annotations

from typing import Iterable

import cv2
import imagehash
import numpy as np
from PIL import Image

CARD_WIDTH, CARD_HEIGHT = 488, 680  # Scryfall "normal" image size
_DETECT_HEIGHT = 800
_POPCOUNT = np.array([bin(value).count("1") for value in range(256)], dtype=np.uint8)


def _ordered_corners(points: np.ndarray) -> np.ndarray:
    """Return corners clockwise from top-left, with a short side on top."""
    centre = points.mean(axis=0)
    angles = np.arctan2(points[:, 1] - centre[1], points[:, 0] - centre[0])
    ring = points[np.argsort(angles)]
    ring = np.roll(ring, -int(np.argmin(ring.sum(axis=1))), axis=0)
    if np.linalg.norm(ring[1] - ring[0]) > np.linalg.norm(ring[2] - ring[1]):
        ring = np.roll(ring, -1, axis=0)
    # A sideways card can start at the lower edge; keep the upper short side first.
    if ring[[0, 1], 1].mean() > ring[[2, 3], 1].mean():
        ring = np.roll(ring, 2, axis=0)
    return ring.astype(np.float32)


def find_cards(bgr: np.ndarray, limit: int = 2) -> list[np.ndarray]:
    """Find card-shaped outlines and return them straightened, largest first."""
    scale = min(1.0, _DETECT_HEIGHT / bgr.shape[0])
    small = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    image_area = small.shape[0] * small.shape[1]

    quads: list[tuple[float, np.ndarray]] = []
    for low, high in ((30, 90), (75, 200)):
        edges = cv2.dilate(cv2.Canny(gray, low, high), np.ones((3, 3), np.uint8))
        contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:12]:
            hull = cv2.convexHull(contour)
            area = cv2.contourArea(hull)
            if area < image_area * 0.12:
                continue
            approx = cv2.approxPolyDP(hull, 0.02 * cv2.arcLength(hull, True), True)
            if len(approx) == 4:
                points = approx.reshape(4, 2).astype(np.float32)
            else:  # rounded corners often leave more than four vertices
                points = cv2.boxPoints(cv2.minAreaRect(hull)).astype(np.float32)
            corners = _ordered_corners(points)
            width = np.linalg.norm(corners[1] - corners[0])
            height = np.linalg.norm(corners[2] - corners[1])
            if not 0.58 <= width / max(height, 1.0) <= 0.85:
                continue
            if any(np.abs(corners - kept).max() < 8 for _, kept in quads):
                continue
            quads.append((area, corners))

    target = np.array(
        [[0, 0], [CARD_WIDTH, 0], [CARD_WIDTH, CARD_HEIGHT], [0, CARD_HEIGHT]],
        dtype=np.float32,
    )
    quads.sort(key=lambda item: item[0], reverse=True)
    return [
        cv2.warpPerspective(
            bgr,
            cv2.getPerspectiveTransform(corners / scale, target),
            (CARD_WIDTH, CARD_HEIGHT),
        )
        for _, corners in quads[:limit]
    ]


def photo_hashes(bgr: np.ndarray) -> list[int]:
    """Hash the plausible framings of the card in a photo.

    Keep this list short: every extra framing is another chance for an unrelated
    card among ~120,000 to look close by coincidence.
    """
    framings = find_cards(bgr)
    if not framings:
        # No outline visible: try the whole frame and its centred card shape.
        height, width = bgr.shape[:2]
        crop_width = min(width, int(height * CARD_WIDTH / CARD_HEIGHT))
        crop_height = min(height, int(crop_width * CARD_HEIGHT / CARD_WIDTH))
        left, top = (width - crop_width) // 2, (height - crop_height) // 2
        framings = [bgr, bgr[top:top + crop_height, left:left + crop_width]]

    hashes: list[int] = []
    for framing in framings:
        rows, columns = framing.shape[:2]
        for inset in (0.0, 0.02, 0.04):
            dy, dx = int(rows * inset), int(columns * inset)
            region = framing[dy:rows - dy, dx:columns - dx]
            image = Image.fromarray(cv2.cvtColor(region, cv2.COLOR_BGR2RGB))
            hashes.append(int(str(imagehash.phash(image)), 16))
    return hashes


class HashIndex:
    """All catalog hashes packed for fast Hamming-distance search."""

    def __init__(self, rows: Iterable[tuple[str, str, str]]) -> None:
        """Index ``(scryfall_id, hex_hash, card_name)`` rows."""
        ids: list[str] = []
        names: list[str] = []
        values: list[int] = []
        for scryfall_id, hex_hash, name in rows:
            text = str(hex_hash or "").strip()
            if not scryfall_id or len(text) != 16:
                continue
            try:
                value = int(text, 16)
            except ValueError:
                continue
            ids.append(str(scryfall_id))
            names.append(str(name or "").strip())
            values.append(value)
        self.ids = ids
        self.names = names
        self.values = np.array(values, dtype=np.uint64)
        self._positions = {scryfall_id: index for index, scryfall_id in enumerate(ids)}
        self._by_name: dict[str, list[str]] = {}
        for scryfall_id, name in zip(ids, names):
            self._by_name.setdefault(name.casefold(), []).append(scryfall_id)

    def printings_named(self, name: str) -> list[str]:
        return self._by_name.get(str(name or "").strip().casefold(), [])

    def name_of(self, scryfall_id: str) -> str:
        return self.names[self._positions[scryfall_id]]

    def __len__(self) -> int:
        return len(self.ids)

    def distances(self, hashes: list[int]) -> np.ndarray:
        """Smallest Hamming distance from any photo hash, per catalog entry."""
        best = np.full(len(self.ids), 64, dtype=np.uint16)
        for value in hashes:
            difference = np.bitwise_xor(self.values, np.uint64(value))
            counts = _POPCOUNT[difference.view(np.uint8)].reshape(-1, 8).sum(axis=1)
            np.minimum(best, counts.astype(np.uint16), out=best)
        return best

    def nearest(self, distances: np.ndarray, limit: int = 12) -> list[tuple[str, int]]:
        order = np.argsort(distances, kind="stable")[:limit]
        return [(self.ids[i], int(distances[i])) for i in order]

    def ranked(self, distances: np.ndarray, scryfall_ids: Iterable[str]) -> list[tuple[str, int]]:
        """Order the given printings by how closely they match the photo."""
        found = [
            (scryfall_id, int(distances[self._positions[scryfall_id]]))
            for scryfall_id in scryfall_ids
            if scryfall_id in self._positions
        ]
        return sorted(found, key=lambda item: item[1])


# An image match is trusted on its own only when it is close and clearly ahead of
# every differently named card. The lead matters more than the distance.
CONFIDENT_DISTANCE = 12
CONFIDENT_LEAD = 4
# How far a named printing may trail a trusted image match before the title-OCR
# name is treated as wrong.
NAME_MARGIN = 10
# Short list offered for the user to choose from when nothing is conclusive.
POSSIBLE_DISTANCE = 14
POSSIBLE_LIMIT = 8


def choose_matches(
    index: HashIndex,
    distances: np.ndarray,
    name: str = "",
    limit: int = 12,
) -> tuple[str, bool, list[tuple[str, int]]]:
    """Combine image distance with the title-OCR card name.

    Returns ``(mode, confident, [(scryfall_id, distance), ...])``. ``mode`` is
    ``"name_and_image"``, ``"image"``, ``"possible"``, or ``"none"``.
    """
    nearest = index.nearest(distances, 200)
    if not nearest:
        return "none", False, []
    best_id, best = nearest[0]
    best_name = index.name_of(best_id).casefold()
    runner_up = next(
        (distance for scryfall_id, distance in nearest
         if index.name_of(scryfall_id).casefold() != best_name),
        64,
    )
    trusted = best <= CONFIDENT_DISTANCE and runner_up - best >= CONFIDENT_LEAD

    named = index.ranked(distances, index.printings_named(name))[:limit]
    if named and not (trusted and named[0][1] > best + NAME_MARGIN):
        clear = len(named) == 1 or named[1][1] - named[0][1] >= CONFIDENT_LEAD
        return "name_and_image", clear and named[0][1] <= CONFIDENT_DISTANCE, named
    if trusted:
        printings = [
            (scryfall_id, distance) for scryfall_id, distance in nearest
            if index.name_of(scryfall_id).casefold() == best_name and distance <= best + 2
        ][:limit]
        return "image", len(printings) == 1, printings
    if best <= POSSIBLE_DISTANCE:
        possible = [item for item in nearest if item[1] <= best + 2][:POSSIBLE_LIMIT]
        return "possible", False, possible
    return "none", False, []
