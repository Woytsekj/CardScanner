"""Regression tests for enlarged, title-focused OCR crops."""

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_engine():
    imagehash = types.ModuleType("imagehash")
    easyocr = types.ModuleType("easyocr")
    easyocr.Reader = lambda *args, **kwargs: object()
    thefuzz = types.ModuleType("thefuzz")
    thefuzz.fuzz = types.SimpleNamespace()
    thefuzz.process = types.SimpleNamespace()
    with patch.dict(sys.modules, {
        "imagehash": imagehash,
        "easyocr": easyocr,
        "thefuzz": thefuzz,
    }):
        spec = importlib.util.spec_from_file_location(
            "scanner_engine_title_ocr_test", ROOT / "scanner_engine.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class TitleOcrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.eng = load_engine()

    def test_title_variants_include_name_only_and_full_width_fallbacks(self):
        crop = np.zeros((1000, 720, 3), dtype=np.uint8)
        variants = self.eng._title_ocr_variants(crop)
        labels = [label for label, _image in variants]

        self.assertEqual(
            labels,
            [
                "name-focused-color-2x",
                "name-focused-clahe-2x",
                "name-focused-otsu-2x",
                "full-title-color-2x",
            ],
        )
        self.assertTrue(all(image.shape[0] >= 400 for _label, image in variants))
        self.assertTrue(all(image.shape[1] > 1000 for _label, image in variants))
        self.assertEqual(variants[0][1].ndim, 3)
        self.assertEqual(variants[1][1].ndim, 2)
        self.assertEqual(variants[2][1].ndim, 2)

    def test_title_ocr_returns_best_catalog_match_and_stops_on_strong_match(self):
        class FakeReader:
            def __init__(self):
                self.calls = []

            def readtext(self, image, detail=0):
                self.calls.append((image.shape, detail))
                return ["Thranduil, the Elvenking"]

        reader = FakeReader()
        previous_reader = self.eng.reader
        previous_names = self.eng.all_card_names
        previous_fuzz = self.eng.fuzz
        previous_process = self.eng.process
        self.eng.reader = reader
        self.eng.all_card_names = ["Thranduil, the Elvenking", "Thranduil"]
        self.eng.fuzz = types.SimpleNamespace(WRatio=object())
        self.eng.process = types.SimpleNamespace(
            extract=lambda text, names, **kwargs: [
                ("Thranduil, the Elvenking", 98, None)
            ]
        )
        try:
            result = self.eng._read_best_title(
                np.zeros((1000, 720, 3), dtype=np.uint8)
            )
        finally:
            self.eng.reader = previous_reader
            self.eng.all_card_names = previous_names
            self.eng.fuzz = previous_fuzz
            self.eng.process = previous_process

        self.assertEqual(result[0], "Thranduil, the Elvenking")
        self.assertEqual(result[1], 98.0)
        self.assertEqual(result[2], "thranduil, the elvenking")
        self.assertEqual(len(reader.calls), 1)

    def test_empty_or_invalid_sized_title_crop_returns_no_variants(self):
        self.assertEqual(
            self.eng._title_ocr_variants(np.zeros((4, 720, 3), dtype=np.uint8)),
            [],
        )
        self.assertEqual(
            self.eng._title_ocr_variants(np.zeros((100, 4, 3), dtype=np.uint8)),
            [],
        )


    def test_split_face_ocr_fallback_matches_a_room_face_alias(self):
        class FakeReader:
            def __init__(self):
                self.calls = 0

            def readtext(self, image, detail=0):
                self.calls += 1
                # Four regular title variants run first. The first rotated
                # full-card pass then sees one Room door's title.
                if self.calls == 5:
                    return ["Locker Room"]
                return []

        reader = FakeReader()
        previous = {
            "reader": self.eng.reader,
            "all_card_names": self.eng.all_card_names,
            "cards_by_name": self.eng.cards_by_name,
            "fuzz": self.eng.fuzz,
            "process": self.eng.process,
        }
        self.eng.reader = reader
        self.eng.all_card_names = [
            "Bottomless Pool // Locker Room",
            "Bottomless Pool",
            "Locker Room",
        ]
        self.eng.cards_by_name = {
            "bottomless pool // locker room": [
                {"name": "Bottomless Pool // Locker Room"}
            ],
            "bottomless pool": [
                {"name": "Bottomless Pool // Locker Room"}
            ],
            "locker room": [
                {"name": "Bottomless Pool // Locker Room"}
            ],
        }
        self.eng.fuzz = types.SimpleNamespace(WRatio=object())
        self.eng.process = types.SimpleNamespace(
            extract=lambda text, names, **kwargs: [
                ("Locker Room", 96, None)
            ]
        )
        try:
            result = self.eng._read_best_title(
                np.zeros((1000, 720, 3), dtype=np.uint8)
            )
        finally:
            self.eng.reader = previous["reader"]
            self.eng.all_card_names = previous["all_card_names"]
            self.eng.cards_by_name = previous["cards_by_name"]
            self.eng.fuzz = previous["fuzz"]
            self.eng.process = previous["process"]

        self.assertEqual(result[0], "Locker Room")
        self.assertEqual(result[1], 96.0)
        self.assertEqual(result[2], "locker room")
        self.assertEqual(reader.calls, 6)

    def test_split_face_fallback_does_not_accept_one_face_card_names(self):
        class FakeReader:
            def readtext(self, image, detail=0):
                return ["Bottomless Pool"]

        previous_reader = self.eng.reader
        previous_names = self.eng.all_card_names
        previous_by_name = self.eng.cards_by_name
        previous_fuzz = self.eng.fuzz
        previous_process = self.eng.process
        self.eng.reader = FakeReader()
        self.eng.all_card_names = ["Bottomless Pool"]
        self.eng.cards_by_name = {
            "bottomless pool": [{"name": "Bottomless Pool"}]
        }
        self.eng.fuzz = types.SimpleNamespace(WRatio=object())
        self.eng.process = types.SimpleNamespace(
            extract=lambda text, names, **kwargs: [("Bottomless Pool", 99, None)]
        )
        try:
            result = self.eng._read_split_face_title(
                np.zeros((1000, 720, 3), dtype=np.uint8),
                ("Unknown normal card", 40.0, "blurred"),
            )
        finally:
            self.eng.reader = previous_reader
            self.eng.all_card_names = previous_names
            self.eng.cards_by_name = previous_by_name
            self.eng.fuzz = previous_fuzz
            self.eng.process = previous_process

        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
