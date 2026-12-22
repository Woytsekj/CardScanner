"""Encryption of backup files with the ``age`` tool (https://age-encryption.org).

Design:

* Backups are encrypted to one or more **public** recipient keys. The backup
  host therefore holds nothing that can decrypt a backup; if the NAS or the
  backup container is compromised, existing archives stay unreadable.
* The matching **private** identity file lives offline (password manager,
  hardware token, sealed envelope). It is needed only to verify or restore.
* ``age`` is a small, widely packaged tool, so a backup can be decrypted for
  disaster recovery without any CardScanner code: ``age -d -i key file.age``.
* No key material is ever passed on a command line or written to a log.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

# Classic X25519 recipients are 62 characters; hybrid ML-KEM-768 +
# X25519 recipients are 1,959 characters.
RECIPIENT_PATTERN = re.compile(
    r"^age1(?:[02-9ac-hj-np-z]{58}|pq1[02-9ac-hj-np-z]{1952})$"
)
# Anything that looks like key material is scrubbed from error text.
_SECRET_PATTERNS = (
    re.compile(r"AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{20,}"),
    re.compile(r"(postgres(?:ql)?://[^:/\s@]+:)[^@\s]+(@)"),
    re.compile(r"(?i)(password|passwd|pwd|pgpassword)(\s*[=:]\s*)\S+"),
)


class BackupEncryptionError(RuntimeError):
    """Raised for configuration or tool failures. Messages never contain key material."""


def redact(text: str, *extra_secrets: str) -> str:
    """Remove credentials, DSN passwords and age secret keys from diagnostic text."""
    out = str(text or "")
    for secret in extra_secrets:
        if secret:
            out = out.replace(secret, "[redacted]")
    out = _SECRET_PATTERNS[0].sub("[redacted-age-key]", out)
    out = _SECRET_PATTERNS[1].sub(r"\1[redacted]\2", out)
    out = _SECRET_PATTERNS[2].sub(r"\1\2[redacted]", out)
    return out


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise BackupEncryptionError(
            f"The '{name}' program is required for encrypted backups but was not found. "
            "Install age (apt install age) or use the CardScanner backup image."
        )
    return path


def age_available() -> bool:
    return bool(shutil.which("age") and shutil.which("age-keygen"))


def parse_recipients(inline: str = "", file_path: str = "") -> list[str]:
    """Collect public recipient keys from a comma/space separated string and/or a file."""
    items: list[str] = []
    for token in re.split(r"[\s,]+", inline or ""):
        if token:
            items.append(token)
    if file_path:
        path = Path(file_path)
        if not path.is_file():
            raise BackupEncryptionError("BACKUP_AGE_RECIPIENTS_FILE does not exist or is not a file")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                items.append(line)
    for item in items:
        if item.startswith("AGE-SECRET-KEY"):
            raise BackupEncryptionError(
                "A SECRET age key was supplied where a public recipient (age1...) is expected. "
                "Never put the private key on the backup host."
            )
        if not RECIPIENT_PATTERN.match(item):
            raise BackupEncryptionError("Invalid age recipient; expected a public key starting with 'age1'")
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)

    recipient_kinds = {
        "post-quantum" if item.startswith("age1pq1") else "classic"
        for item in seen
    }
    if len(recipient_kinds) > 1:
        raise BackupEncryptionError(
            "Classic and post-quantum age recipients cannot be mixed in one backup"
        )

    return seen


def _run(args: list[str]) -> subprocess.CompletedProcess:
    # Keep the environment minimal: nothing here needs database credentials.
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG", "TMPDIR", "TEMP", "TMP"}}
    result = subprocess.run(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode:
        raise BackupEncryptionError(
            f"{Path(args[0]).name} failed ({result.returncode}): {redact(result.stderr or 'no diagnostic output').strip()[-500:]}"
        )
    return result


def encrypt_file(source: Path, destination: Path, recipients: list[str]) -> None:
    if not recipients:
        raise BackupEncryptionError("No age recipients configured")
    args = [_tool("age"), "--encrypt"]
    for recipient in recipients:
        args += ["--recipient", recipient]
    args += ["--output", str(destination), str(source)]
    _run(args)
    os.chmod(destination, 0o600)
    if not destination.is_file() or destination.stat().st_size <= 0:
        raise BackupEncryptionError("Encryption produced no output")


def check_identity_file(identity_file: str | Path, *, forbidden_dirs: tuple[Path, ...] = ()) -> Path:
    """Validate the private key location without ever reading or printing it."""
    path = Path(identity_file).expanduser()
    if not path.is_file():
        raise BackupEncryptionError("The age identity (private key) file was not found. Is it mounted or the path correct?")
    resolved = path.resolve()
    for directory in forbidden_dirs:
        try:
            resolved.relative_to(directory.resolve())
        except ValueError:
            continue
        raise BackupEncryptionError(
            "Refusing to use a private key stored inside a backup directory; "
            "keys must be kept apart from the backups they protect"
        )
    return resolved


def decrypt_file(source: Path, destination: Path, identity_file: str | Path, *, forbidden_dirs: tuple[Path, ...] = ()) -> None:
    identity = check_identity_file(identity_file, forbidden_dirs=forbidden_dirs)
    args = [_tool("age"), "--decrypt", "--identity", str(identity), "--output", str(destination), str(source)]
    try:
        _run(args)
    except BackupEncryptionError as exc:
        destination.unlink(missing_ok=True)
        raise BackupEncryptionError(
            f"Could not decrypt the backup (wrong key, or a damaged file). {exc}"
        ) from None
    os.chmod(destination, 0o600)


def _inside(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def find_git_root(path: Path) -> Path | None:
    current = path.resolve()
    for candidate in [current, *current.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def generate_keypair(output: str | Path, *, forbidden_dirs: tuple[Path, ...] = ()) -> str:
    """Create an age identity file (mode 0600) and return its PUBLIC recipient string.

    Refuses to write inside a backup directory or a Git checkout, so the private key
    cannot end up beside the backups or in the repository.
    """
    target = Path(output).expanduser()
    if target.exists():
        raise BackupEncryptionError("Refusing to overwrite an existing file")
    parent = target.parent.resolve()
    if not parent.is_dir():
        raise BackupEncryptionError("The output directory does not exist")
    for directory in forbidden_dirs:
        if directory and _inside(parent, directory):
            raise BackupEncryptionError("Refusing to create the private key inside a backup directory")
    if find_git_root(parent):
        raise BackupEncryptionError("Refusing to create the private key inside a Git repository; choose a folder outside it")
    result = _run([_tool("age-keygen"), "--output", str(target)])
    os.chmod(target, 0o600)
    output = "\n".join((result.stderr or "", result.stdout or ""))
    recipient = next(
        (
            token
            for line in output.splitlines()
            for token in line.strip().split()
            if RECIPIENT_PATTERN.fullmatch(token)
        ),
        None,
    )
    if recipient is None:
        raise BackupEncryptionError("age-keygen did not report a supported public recipient")
    return recipient
