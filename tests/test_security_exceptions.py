"""Tests for the time-limited security exception policy."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_security_exceptions", ROOT / ".github/scripts/check_security_exceptions.py")
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)

TODAY = dt.date(2026, 6, 1)


def entry(**over):
    base = {
        "id": "CVE-2099-0001", "tool": "trivy", "owner": "someone",
        "justification": "not reachable; fix not released", "review_by": "2026-07-01",
    }
    base.update(over)
    return base


def run(entries):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "x.json"
        path.write_text(json.dumps({"exceptions": entries}), encoding="utf-8")
        return checker.load(path, today=TODAY)


class ExceptionPolicyTests(unittest.TestCase):
    def test_committed_file_is_valid(self):
        active, errors = checker.load()
        self.assertEqual(errors, [])

    def test_valid_entry_is_active(self):
        active, errors = run([entry()])
        self.assertEqual((len(active), errors), (1, []))

    def test_expired_entry_is_an_error_not_silently_dropped(self):
        active, errors = run([entry(review_by="2026-05-31")])
        self.assertEqual(active, [])
        self.assertIn("expired", errors[0])

    def test_review_date_is_required_and_capped(self):
        self.assertTrue(run([entry(review_by="")])[1])
        self.assertTrue(run([entry(review_by="2027-12-31")])[1])
        self.assertTrue(run([entry(review_by="soon")])[1])

    def test_owner_and_justification_are_required(self):
        self.assertTrue(run([entry(owner="")])[1])
        self.assertTrue(run([entry(justification=" ")])[1])

    def test_unknown_tool_and_duplicates_are_rejected(self):
        self.assertTrue(run([entry(tool="other")])[1])
        self.assertTrue(run([entry(), entry()])[1])


if __name__ == "__main__":
    unittest.main()
