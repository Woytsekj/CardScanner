"""Run pip-audit for the installed environment, honouring active exceptions."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_security_exceptions as exceptions  # noqa: E402


def main() -> int:
    active, errors = exceptions.load()
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    cmd = ["pip-audit", "--strict", "--progress-spinner", "off", "-r", "requirements.txt"]
    for entry in active:
        if entry["tool"] == "pip-audit":
            cmd += ["--ignore-vuln", entry["id"]]
            print(f"Excepted {entry['id']} until {entry['review_by']} (owner {entry['owner']}).")
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
