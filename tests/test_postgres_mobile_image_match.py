"""Tests for matching a phone photo against the catalog's artwork hashes."""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import cv2
import imagehash
import numpy as np
from PIL import Image

from postgres.postgres_app_db import connect_app_database
from postgres.postgres_db import close_pool, open_pool, run_migrations
from scanner_matching import HashIndex, choose_matches, find_cards, photo_hashes


def fake_card(seed: int) -> np.ndarray:
    """A card-sized picture with a dark border and distinctive large shapes."""
    rng = np.random.default_rng(seed)
    card = np.full((680, 488, 3), 25, np.uint8)
    blocks = rng.integers(40, 255, size=(8, 6, 3), dtype=np.uint8)
    card[30:650, 30:458] = cv2.resize(blocks, (428, 620), interpolation=cv2.INTER_NEAREST)
    return card


def fake_photo(card: np.ndarray) -> np.ndarray:
    """The card lying slightly askew on a lighter table."""
    photo = np.full((1600, 900, 3), 200, np.uint8)
    corners = np.float32([[130, 280], [760, 300], [745, 1185], [110, 1160]])
    matrix = cv2.getPerspectiveTransform(
        np.float32([[0, 0], [488, 0], [488, 680], [0, 680]]), corners
    )
    return cv2.warpPerspective(card, matrix, (900, 1600), photo, borderMode=cv2.BORDER_TRANSPARENT)


def catalog_hash(card: np.ndarray) -> str:
    return str(imagehash.phash(Image.fromarray(cv2.cvtColor(card, cv2.COLOR_BGR2RGB))))


class ImageMatchingTests(unittest.TestCase):
    def test_card_is_found_straightened_and_matched(self):
        cards = [fake_card(seed) for seed in range(30)]
        index = HashIndex(
            (f"id-{n}", catalog_hash(card), f"Card {n}") for n, card in enumerate(cards)
        )
        photo = fake_photo(cards[7])

        self.assertTrue(find_cards(photo))
        mode, confident, matches = choose_matches(index, index.distances(photo_hashes(photo)))

        self.assertEqual((mode, confident, matches[0][0]), ("image", True, "id-7"))

    def test_name_and_artwork_are_combined(self):
        index = HashIndex([
            ("old", "00000000000000ff", "Forest"),
            ("new", "0000000000000000", "Forest"),
            ("other", "ffffffffffffffff", "Island"),
        ])
        distances = index.distances([0x0000000000000001])

        mode, confident, matches = choose_matches(index, distances, "forest")
        self.assertEqual((mode, confident), ("name_and_image", True))
        self.assertEqual([item[0] for item in matches], ["new", "old"])

        # A wrong title guess must not override an unmistakable artwork match.
        mode, _, matches = choose_matches(index, distances, "Island")
        self.assertEqual((mode, matches[0][0]), ("image", "new"))

    def test_two_equally_close_cards_are_offered_but_not_confirmed(self):
        index = HashIndex([
            ("a", "0000000000000001", "Alpha"),
            ("b", "0000000000000002", "Beta"),
        ])

        mode, confident, matches = choose_matches(index, index.distances([0]))
        self.assertEqual((mode, confident), ("possible", False))
        self.assertEqual({item[0] for item in matches}, {"a", "b"})
        self.assertEqual(
            choose_matches(index, index.distances([0xFFFFFFFFFFFFFFFF])), ("none", False, [])
        )


@unittest.skipUnless(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres",
    "Run with the PostgreSQL backend and development DSN configured",
)
class MobileImageMatchHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        open_pool()
        run_migrations()

        import app as app_module

        cls.app_module = app_module
        app_module.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        close_pool()

    def setUp(self):
        self.username = f"pg-image-match-{uuid4().hex}"
        conn = connect_app_database()
        try:
            conn.execute(
                "INSERT INTO app.users (username, password_hash, is_admin, role, is_superadmin, active) "
                "VALUES (?, 'unused', TRUE, 'admin', FALSE, TRUE)",
                (self.username,),
            )
            conn.commit()
        finally:
            conn.close()
        self.client = self.app_module.app.test_client()
        with self.client.session_transaction() as session:
            session["username"] = self.username
            session["csrf_token"] = "image-match-csrf"

    def tearDown(self):
        conn = connect_app_database()
        try:
            conn.execute("DELETE FROM app.users WHERE username = ?", (self.username,))
            conn.commit()
        finally:
            conn.close()

    def upload(self, data: bytes, csrf: str = "image-match-csrf"):
        return self.client.post(
            "/api/scanner/mobile/match-image",
            data={"card_image": (io.BytesIO(data), "card.jpg"), "name": ""},
            headers={"X-CSRFToken": csrf},
            content_type="multipart/form-data",
        )

    def test_uploaded_photo_returns_the_matching_printing_first(self):
        cards = [fake_card(seed) for seed in range(5)]
        index = HashIndex(
            (f"id-{n}", catalog_hash(card), f"Card {n}") for n, card in enumerate(cards)
        )
        rows = [{"scryfall_id": f"id-{n}", "name": f"Card {n}"} for n in range(5)]
        jpeg = cv2.imencode(".jpg", fake_photo(cards[3]))[1].tobytes()

        with patch.object(self.app_module, "_scanner_mobile_hash_index", return_value=index), \
                patch.object(self.app_module, "_scanner_mobile_catalog_search", return_value=rows):
            body = self.upload(jpeg).get_json()

        self.assertTrue(body["success"], body)
        self.assertTrue(body["confident"])
        self.assertEqual(body["results"][0]["name"], "Card 3")

    def test_catalog_hashes_load_from_postgres(self):
        self.assertIsInstance(len(self.app_module._scanner_mobile_hash_index()), int)

    def test_bad_uploads_and_missing_csrf_are_rejected(self):
        self.assertEqual(self.upload(b"not an image").status_code, 400)
        self.assertNotEqual(self.upload(b"x", csrf="wrong").status_code, 200)


if __name__ == "__main__":
    unittest.main()
