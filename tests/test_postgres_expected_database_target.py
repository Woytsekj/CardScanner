"""Prevent runtime PostgreSQL helpers from pinning the database to dev."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
POSTGRES_SOURCE = ROOT / "postgres"


class ConfiguredPostgresDatabaseTargetTests(unittest.TestCase):
    def test_runtime_modules_do_not_override_the_configured_database(self):
        offenders = []

        for source_path in sorted(POSTGRES_SOURCE.glob("*.py")):
            tree = ast.parse(
                source_path.read_text(encoding="utf-8"),
                filename=str(source_path),
            )
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue

                function = node.func
                function_name = (
                    function.id
                    if isinstance(function, ast.Name)
                    else function.attr
                    if isinstance(function, ast.Attribute)
                    else None
                )
                if function_name != "connect_app_database":
                    continue

                for keyword in node.keywords:
                    if (
                        keyword.arg == "expected_database"
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value == "cardscanner_dev"
                    ):
                        offenders.append(
                            f"{source_path.relative_to(ROOT)}:{node.lineno}"
                        )

        self.assertEqual(
            offenders,
            [],
            "Runtime modules must use CARD_SCANNER_POSTGRES_EXPECTED_DATABASE "
            "through connect_app_database() instead of hard-coding the dev DB.",
        )


if __name__ == "__main__":
    unittest.main()
