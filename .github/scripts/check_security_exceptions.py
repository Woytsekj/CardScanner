"""Validate .github/security-exceptions.json and print the ids for one tool.

Usage:
  check_security_exceptions.py            validate only
  check_security_exceptions.py --ids TOOL print non-expired ids for TOOL, one per line
  check_security_exceptions.py --trivyignore PATH  write a Trivy ignore file (with expiry dates)
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "security-exceptions.json"
TOOLS = {"pip-audit", "trivy"}
MAX_DAYS = 90
REQUIRED = ("id", "tool", "owner", "justification", "review_by")


def load(path: Path = PATH, today: dt.date | None = None):
    """Return (active_entries, errors)."""
    today = today or dt.date.today()
    errors: list[str] = []
    active = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"cannot read {path}: {exc}"]
    entries = data.get("exceptions")
    if not isinstance(entries, list):
        return [], ["'exceptions' must be a list"]
    seen = set()
    for i, entry in enumerate(entries):
        label = f"exceptions[{i}]"
        if not isinstance(entry, dict):
            errors.append(f"{label}: must be an object")
            continue
        missing = [k for k in REQUIRED if not str(entry.get(k, "")).strip()]
        if missing:
            errors.append(f"{label}: missing {', '.join(missing)}")
            continue
        label = f"{label} ({entry['id']})"
        if entry["tool"] not in TOOLS:
            errors.append(f"{label}: tool must be one of {sorted(TOOLS)}")
        if (entry["tool"], entry["id"]) in seen:
            errors.append(f"{label}: duplicate")
        seen.add((entry["tool"], entry["id"]))
        try:
            review_by = dt.date.fromisoformat(entry["review_by"])
        except ValueError:
            errors.append(f"{label}: review_by must be YYYY-MM-DD")
            continue
        if review_by < today:
            errors.append(f"{label}: expired on {review_by}; fix the finding or renew with a new justification")
            continue
        if (review_by - today).days > MAX_DAYS:
            errors.append(f"{label}: review_by is more than {MAX_DAYS} days away")
            continue
        active.append(entry)
    return active, errors


def main(argv: list[str]) -> int:
    active, errors = load()
    if errors:
        for message in errors:
            print(f"::error::security-exceptions.json: {message}", file=sys.stderr)
        return 1
    if len(argv) == 3 and argv[1] == "--trivyignore":
        lines = [f"{e['id']} exp:{e['review_by']}" for e in active if e["tool"] == "trivy"]
        Path(argv[2]).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        print(f"Wrote {len(lines)} Trivy exception(s) to {argv[2]}.")
    elif len(argv) == 3 and argv[1] == "--ids":
        for entry in active:
            if entry["tool"] == argv[2]:
                print(entry["id"])
    else:
        print(f"{len(active)} active security exception(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
