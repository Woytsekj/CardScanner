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


if __name__ == "__main__":
    unittest.main()
