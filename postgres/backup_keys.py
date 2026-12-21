"""Create a backup encryption key pair (run on an admin machine, not the backup host).

    python3 -m postgres.backup_keys generate --out /secure/place/cardscanner-backup.agekey

Prints the PUBLIC recipient to put in BACKUP_AGE_RECIPIENTS. The private identity file
is written with mode 0600 and must be stored offline (see postgres/docs/POSTGRES_BACKUPS.md).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from postgres.backup_encryption import BackupEncryptionError, generate_keypair


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a CardScanner backup encryption key pair.")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="Create a new age key pair")
    gen.add_argument("--out", required=True, help="Where to write the PRIVATE key file (must not exist)")
    args = parser.parse_args(argv)
    forbidden = tuple(Path(p) for p in (os.environ.get("BACKUP_DIR"), os.environ.get("BACKUP_OFFSITE_DIR")) if p)
    try:
        recipient = generate_keypair(args.out, forbidden_dirs=forbidden)
    except BackupEncryptionError as exc:
        print(f"ERROR: {exc}")
        return 1
    print(f"Private key written to: {args.out}  (mode 0600)")
    print("Store it OFFLINE now (password manager attachment, encrypted USB, printed copy in a safe).")
    print("It is never needed on the backup host and must never be committed to Git.")
    print()
    print("Public recipient (safe to put in .env):")
    print(f"BACKUP_AGE_RECIPIENTS={recipient}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
