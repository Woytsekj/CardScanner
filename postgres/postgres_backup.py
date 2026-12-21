"""PostgreSQL custom-format backups: optional encryption, retention, offsite copy,
application-data archive, and restore verification (see postgres/docs/POSTGRES_BACKUPS.md)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from postgres import backup_encryption as enc

DEFAULT_BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/backups"))
DEFAULT_RETENTION = max(1, int(os.environ.get("BACKUP_RETENTION", "2")))
DEFAULT_TIMEZONE = os.environ.get("BACKUP_TIMEZONE", "America/New_York").strip() or "UTC"
REQUIRED_SCHEMAS = ("app", "catalog")
REQUIRED_TABLES = (
    ("app", "people"), ("app", "users"), ("app", "inventory"), ("app", "decklists"),
    ("catalog", "cards"), ("catalog", "printings"), ("catalog", "sets"), ("catalog", "tags"),
)


SET_FILE = re.compile(
    r"^cardscanner_(?P<kind>postgres|appdata)_(?P<stamp>.+?)\.(?:dump|tar\.gz)(?:\.age)?(?:\.json)?$"
)
MAX_APP_DATA_FILE_BYTES = 512 * 1024 * 1024


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _settings() -> dict:
    """Read backup options at call time so they can be changed without restarting tests."""
    offsite = os.environ.get("BACKUP_OFFSITE_DIR", "").strip()
    raw_paths = [p.strip() for p in os.environ.get("BACKUP_APP_DATA_PATHS", "deck_covers").split(",") if p.strip()]
    for path in raw_paths:
        if path.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", path) or re.match(r"^[A-Za-z]:", path):
            raise RuntimeError("BACKUP_APP_DATA_PATHS entries must be folders inside DATA_DIR")
    paths = [p.strip("/") for p in raw_paths]
    return {
        "recipients": enc.parse_recipients(os.environ.get("BACKUP_AGE_RECIPIENTS", ""), os.environ.get("BACKUP_AGE_RECIPIENTS_FILE", "").strip()),
        "require_encryption": _flag("BACKUP_REQUIRE_ENCRYPTION"),
        "retention_days": _int_env("BACKUP_RETENTION_DAYS", 0),
        "offsite_dir": Path(offsite) if offsite else None,
        "allow_plain_offsite": _flag("BACKUP_OFFSITE_ALLOW_PLAINTEXT"),
        "include_app_data": _flag("BACKUP_INCLUDE_APP_DATA", True),
        "app_data_paths": paths,
        "data_dir": Path(os.environ.get("DATA_DIR", "/data")),
        "staging_dir": Path(os.environ.get("BACKUP_STAGING_DIR", "").strip() or tempfile.gettempdir()),
    }


def _secure_directory(path: Path, label: str = "backup") -> Path:
    """Create the folder private to its owner; warn (never silently) if an existing one is open."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if os.name == "posix" and mode & 0o077:
            print(
                f"[BACKUP] WARNING: the {label} directory is accessible to other users (mode {mode:04o}). "
                "Restrict it to the backup service and administrators (chmod 700), or restrict the share itself.",
                flush=True,
            )
    except OSError:
        pass
    return path


def _zone(name: str | None = None) -> ZoneInfo:
    value = (name or DEFAULT_TIMEZONE).strip() or "UTC"
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError:
        print(f"[BACKUP] Unknown timezone {value!r}; using UTC", flush=True)
        return ZoneInfo("UTC")


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


@contextmanager
def _credentials(dsn: str | None = None):
    """Yield password-free URI, private PGPASSFILE environment, db and password."""
    raw = (dsn or os.environ.get("CARD_SCANNER_POSTGRES_DSN", "")).strip()
    if not raw:
        raise RuntimeError("CARD_SCANNER_POSTGRES_DSN is not configured")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.username or not parsed.path.strip("/"):
        raise RuntimeError("CARD_SCANNER_POSTGRES_DSN must be a PostgreSQL URI with host, user and database")
    try:
        port = parsed.port or 5432
    except ValueError as exc:
        raise RuntimeError("PostgreSQL DSN has an invalid port") from exc

    query = parse_qsl(parsed.query, keep_blank_values=True)
    passwords = [value for key, value in query if key.lower() == "password"]
    if len(passwords) > 1:
        raise RuntimeError("PostgreSQL DSN contains multiple password parameters")
    if any(key.lower() == "sslpassword" for key, _ in query):
        raise RuntimeError("Do not embed sslpassword in the PostgreSQL DSN")
    password = unquote(parsed.password or "") or (passwords[0] if passwords else "") or os.environ.get("PGPASSWORD", "")
    if "\n" in password or "\r" in password:
        raise RuntimeError("PostgreSQL password cannot contain a newline")
    host = parsed.hostname
    user = unquote(parsed.username)
    database = unquote(parsed.path.lstrip("/"))
    host_uri = f"[{host}]" if ":" in host and not host.startswith("[") else host
    safe_uri = urlunsplit((
        parsed.scheme,
        f"{quote(user, safe='')}@{host_uri}:{port}",
        parsed.path,
        urlencode([(k, v) for k, v in query if k.lower() != "password"]),
        "",
    ))
    env = os.environ.copy()
    # Client subprocesses receive only the password-free URI plus PGPASSFILE.
    # Do not leak the original credential-bearing DSN into their environment.
    env.pop("CARD_SCANNER_POSTGRES_DSN", None)
    env.pop("PGPASSWORD", None)
    env.setdefault("PGCONNECT_TIMEOUT", "15")
    with tempfile.TemporaryDirectory(prefix="cardscanner-pg-auth-") as tmp:
        if password:
            path = Path(tmp) / "pgpass"
            # A wildcard database is required because restore verification also
            # connects to postgres and a uniquely named temporary database.
            row = ":".join(_pgpass_escape(v) for v in (host, str(port), "*", user, password))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(row + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(path, 0o600)
            env["PGPASSFILE"] = str(path)
        yield safe_uri, env, database, user, password


def _run(args: list[str], env: dict[str, str], password: str = "") -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode:
        error = enc.redact(result.stderr or "no diagnostic output", password)
        raise RuntimeError(f"{Path(args[0]).name} failed ({result.returncode}): {error.strip()[-3000:]}")
    return result


def _identity(dsn: str, env: dict[str, str], password: str = "") -> dict[str, str]:
    query = "SELECT current_database(), current_user, current_setting('server_version');"
    out = _run(["psql", "-X", "--no-password", "-A", "-t", "-F", "|", "--dbname", dsn, "--command", query], env, password).stdout.strip()
    parts = out.split("|", 2)
    if len(parts) != 3 or not all(parts):
        raise RuntimeError("Could not determine PostgreSQL database identity")
    return {"database": parts[0], "user": parts[1], "server_version": parts[2]}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _database_dsn(base: str, database: str) -> str:
    parsed = urlsplit(base)
    return urlunsplit((parsed.scheme, parsed.netloc, "/" + quote(database, safe=""), parsed.query, ""))


def _regular_files(directory: Path) -> list[Path]:
    """Backup files in ``directory`` (never following symlinks or leaving the folder)."""
    out = []
    for entry in directory.iterdir():
        if SET_FILE.match(entry.name) and entry.is_file() and not entry.is_symlink():
            out.append(entry)
    return out


def _prune(directory: Path, retention: int, retention_days: int = 0, now: float | None = None) -> list[str]:
    """Remove whole backup sets that are beyond the newest ``retention`` AND older than ``retention_days``.

    A set is a dump, its application-data archive and their .json sidecars. Only files that
    match CardScanner's own naming are touched, symlinks are never followed, and the newest
    set is never removed. Deletion is not forensic erasure: encryption is what protects
    expired copies that may linger on snapshots or offsite media.
    """
    import time as _time

    now = _time.time() if now is None else now
    groups: dict[str, list[Path]] = {}
    for entry in _regular_files(directory):
        groups.setdefault(SET_FILE.match(entry.name).group("stamp"), []).append(entry)
    ordered = sorted(groups.items(), key=lambda item: max(f.stat().st_mtime_ns for f in item[1]), reverse=True)
    removed: list[str] = []
    for stamp, files in ordered[max(1, retention):]:
        newest = max(f.stat().st_mtime for f in files)
        if retention_days > 0 and now - newest < retention_days * 86400:
            continue
        for old in files:
            old.unlink(missing_ok=True)
        removed.append(stamp)
        print(f"[BACKUP] Removed expired backup set {stamp} from {directory.name}", flush=True)
    return removed


def _toc_entries(archive: Path, env: dict[str, str], password: str = "") -> int:
    """Count the table-of-contents entries of a custom-format dump (fails on a damaged dump)."""
    out = _run(["pg_restore", "--list", str(archive)], env, password).stdout
    return sum(1 for line in out.splitlines() if line.strip() and not line.startswith(";"))


def _table_state(dsn: str, env: dict[str, str], password: str = "") -> dict | None:
    """Row counts of the core tables and the newest applied migration. Best effort."""
    try:
        parts = [f"SELECT '{s}.{t}', count(*)::text FROM {s}.{t}" for s, t in REQUIRED_TABLES]
        parts.append(
            "SELECT 'migration', COALESCE((SELECT max(version) FROM public.cardscanner_schema_migrations), '')"
        )
        out = _run(["psql", "-X", "--no-password", "-A", "-t", "-F", "|", "--dbname", dsn, "--command", " UNION ALL ".join(parts)], env, password).stdout
        tables, migration = {}, ""
        for line in out.splitlines():
            if "|" not in line:
                continue
            name, value = line.split("|", 1)
            if name == "migration":
                migration = value.strip()
            else:
                tables[name] = int(value)
        if len(tables) != len(REQUIRED_TABLES):
            return None
        return {"tables": tables, "migration": migration}
    except Exception:
        return None


def _write_sidecar(path: Path, metadata: dict) -> None:
    with path.open("x", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, 0o600)


def _publish(staged: Path, final: Path) -> None:
    with staged.open("r+b") as f:
        os.fsync(f.fileno())
    os.chmod(staged, 0o600)
    os.replace(staged, final)


def _create_app_data_archive(directory: Path, stamp: str, cfg: dict, encrypt: bool,
                             created_at: datetime, local_time: datetime) -> Path | None:
    """Archive uploaded application files (deck covers by default); config/secrets are excluded."""
    data_dir = cfg["data_dir"]
    sources = [(name, data_dir / name) for name in cfg["app_data_paths"] if (data_dir / name).is_dir()]
    if not sources:
        print("[BACKUP] No application data folders to include; skipping the application-data archive", flush=True)
        return None
    plain_name = f"cardscanner_appdata_{stamp}.tar.gz"
    stored_name = plain_name + (".age" if encrypt else "")
    archive = directory / stored_name
    sidecar = archive.with_suffix(archive.suffix + ".json")
    stage_parent = cfg["staging_dir"] if encrypt else directory
    with tempfile.TemporaryDirectory(prefix=".cardscanner-appdata-", dir=stage_parent) as plain_tmp, \
            tempfile.TemporaryDirectory(prefix=".cardscanner-appdata-out-", dir=directory) as out_tmp:
        tar_path = Path(plain_tmp) / plain_name
        count = 0
        total = 0

        def only_plain_files(info: tarfile.TarInfo):
            nonlocal count, total
            if info.isdir():
                return info
            if not info.isfile() or info.size > MAX_APP_DATA_FILE_BYTES:
                return None  # symlinks, devices and oversized files are never archived
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o600
            count += 1
            total += info.size
            return info

        with tarfile.open(tar_path, "w:gz") as tar:
            for name, source in sources:
                tar.add(source, arcname=name, filter=only_plain_files)
        plain_sha = _sha256(tar_path)
        plain_size = tar_path.stat().st_size
        stored = Path(out_tmp) / stored_name
        if encrypt:
            enc.encrypt_file(tar_path, stored, cfg["recipients"])
        else:
            shutil.move(str(tar_path), stored)
        metadata = {
            "schema_version": 2,
            "kind": "application-data",
            "created_at": created_at.isoformat(),
            "created_at_local": local_time.isoformat(),
            "archive_file": stored_name,
            "archive_size_bytes": stored.stat().st_size,
            "sha256": _sha256(stored),
            "plaintext_sha256": plain_sha,
            "plaintext_size_bytes": plain_size,
            "encrypted": encrypt,
            "encryption": {"tool": "age", "mode": "public-key"} if encrypt else None,
            "included_folders": [name for name, _ in sources],
            "file_count": count,
            "uncompressed_bytes": total,
            "excluded": "configuration, secrets, caches and regenerable catalog downloads",
        }
        meta_staged = Path(out_tmp) / (stored_name + ".json")
        _write_sidecar(meta_staged, metadata)
        _publish(stored, archive)
        try:
            os.replace(meta_staged, sidecar)
        except BaseException:
            archive.unlink(missing_ok=True)
            raise
    print(f"[BACKUP] Created application-data archive {archive.name} ({count} files{', encrypted' if encrypt else ''})", flush=True)
    return archive


def _copy_offsite(files: list[Path], offsite: Path, retention: int, retention_days: int) -> None:
    """Copy a finished backup set to a second location (another share, USB disk, mounted bucket)."""
    offsite = _secure_directory(offsite, "offsite backup")
    for source in files:
        final = offsite / source.name
        tmp = offsite / (".incoming-" + source.name)
        try:
            with source.open("rb") as src, open(tmp, "xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)
    _prune(offsite, retention, retention_days)
    print(f"[BACKUP] Copied {len(files)} file(s) to the offsite location", flush=True)


def create_backup(backup_dir: str | Path | None = None, retention: int | None = None, timezone_name: str | None = None) -> Path:
    cfg = _settings()
    directory = _secure_directory(Path(backup_dir or DEFAULT_BACKUP_DIR))
    keep = max(1, int(DEFAULT_RETENTION if retention is None else retention))
    encrypt = bool(cfg["recipients"])
    if cfg["require_encryption"] and not encrypt:
        raise RuntimeError(
            "BACKUP_REQUIRE_ENCRYPTION is on but no BACKUP_AGE_RECIPIENTS is set; refusing to write a plaintext backup"
        )
    offsite = cfg["offsite_dir"]
    if offsite and not encrypt and not cfg["allow_plain_offsite"]:
        raise RuntimeError(
            "BACKUP_OFFSITE_DIR is set but backups are not encrypted. Configure BACKUP_AGE_RECIPIENTS, "
            "or set BACKUP_OFFSITE_ALLOW_PLAINTEXT=1 to accept an unencrypted offsite copy"
        )
    if encrypt and not enc.age_available():
        enc._tool("age")  # raises a clear installation message
        enc._tool("age-keygen")
    local_time = datetime.now(_zone(timezone_name))
    created_at = datetime.now(timezone.utc)
    stamp = local_time.strftime("%Y-%m-%d_%H-%M-%S_%f_%z")
    plain_name = f"cardscanner_postgres_{stamp}.dump"
    name = plain_name + (".age" if encrypt else "")
    archive = directory / name
    sidecar = archive.with_suffix(archive.suffix + ".json")

    with _credentials() as (dsn, env, database, _user, password):
        identity = _identity(dsn, env, password)
        if identity["database"] != database:
            raise RuntimeError("Connected database does not match configured DSN")
        expected_database = os.environ.get("CARD_SCANNER_POSTGRES_EXPECTED_DATABASE", "").strip()
        if expected_database and identity["database"] != expected_database:
            raise RuntimeError(
                "PostgreSQL backup safety check failed: "
                f"expected database {expected_database!r}, connected to {identity['database']!r}"
            )
        pg_dump_version = _run(["pg_dump", "--version"], env, password).stdout.strip()
        # The readable dump is staged on local storage when encrypting, so it never touches the NAS.
        stage_parent = cfg["staging_dir"] if encrypt else directory
        with tempfile.TemporaryDirectory(prefix=".cardscanner-backup-", dir=stage_parent) as plain_tmp, \
                tempfile.TemporaryDirectory(prefix=".cardscanner-backup-out-", dir=directory) as out_tmp:
            staged_plain = Path(plain_tmp) / plain_name
            before = _table_state(dsn, env, password)
            _run(["pg_dump", "--no-password", "--format=custom", "--file", str(staged_plain), "--dbname", dsn], env, password)
            after = _table_state(dsn, env, password)
            if not staged_plain.is_file() or staged_plain.stat().st_size < 1:
                raise RuntimeError("pg_dump returned without a non-empty archive")
            toc = _toc_entries(staged_plain, env, password)
            plain_sha = _sha256(staged_plain)
            plain_size = staged_plain.stat().st_size
            stored = Path(out_tmp) / name
            if encrypt:
                enc.encrypt_file(staged_plain, stored, cfg["recipients"])
            else:
                os.replace(staged_plain, stored)
            size = stored.stat().st_size
            digest = _sha256(stored)
            stable = bool(before and after and before == after)
            metadata = {
                "schema_version": 2,
                "created_at": created_at.isoformat(),
                "created_at_local": local_time.isoformat(),
                "timezone": getattr(local_time.tzinfo, "key", str(local_time.tzinfo)),
                "database_identity": identity,
                "archive_format": "PostgreSQL custom format" + (", age-encrypted" if encrypt else ""),
                "archive_file": name,
                "archive_size_bytes": size,
                "sha256": digest,
                "plaintext_sha256": plain_sha,
                "plaintext_size_bytes": plain_size,
                "encrypted": encrypt,
                "encryption": {"tool": "age", "mode": "public-key", "recipients": len(cfg["recipients"])} if encrypt else None,
                "pg_dump_version": pg_dump_version,
                "toc_entries": toc,
                "row_counts": (after or {}).get("tables") if stable else None,
                "latest_migration": (after or {}).get("migration") if stable else None,
                "row_counts_stable": stable,
            }
            metadata_staged = Path(out_tmp) / (name + ".json")
            _write_sidecar(metadata_staged, metadata)
            _publish(stored, archive)
            try:
                os.replace(metadata_staged, sidecar)
            except BaseException:
                archive.unlink(missing_ok=True)
                raise
    files = [archive, sidecar]
    app_archive = None
    if cfg["include_app_data"]:
        app_archive = _create_app_data_archive(directory, stamp, cfg, encrypt, created_at, local_time)
        if app_archive:
            files += [app_archive, app_archive.with_suffix(app_archive.suffix + ".json")]
    _prune(directory, keep, cfg["retention_days"])
    print(
        f"[BACKUP] Created PostgreSQL backup {archive.name} ({size:,} bytes, SHA-256 {digest}"
        f"{', encrypted with age' if encrypt else ', NOT encrypted'})",
        flush=True,
    )
    if offsite:
        try:
            _copy_offsite(files, offsite, keep, cfg["retention_days"])
        except Exception as exc:
            # The primary backup exists; report loudly so the missing second copy is not overlooked.
            raise RuntimeError(f"Backup created, but the offsite copy failed: {enc.redact(str(exc))}") from None
    return archive


def latest_backup(backup_dir: str | Path | None = None) -> Path:
    directory = Path(backup_dir or DEFAULT_BACKUP_DIR)
    files = sorted(
        [*directory.glob("cardscanner_postgres_*.dump"), *directory.glob("cardscanner_postgres_*.dump.age")],
        key=lambda p: p.stat().st_mtime_ns, reverse=True,
    )
    if not files:
        raise FileNotFoundError(f"No PostgreSQL backups found in {directory}")
    return files[0]


def _verify_archive_file(archive: Path) -> dict:
    metadata_file = archive.with_suffix(archive.suffix + ".json")
    if not archive.is_file() or not metadata_file.is_file():
        raise FileNotFoundError("Backup archive and its .json sidecar are both required")
    metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
    if archive.stat().st_size != int(metadata.get("archive_size_bytes", -1)):
        raise RuntimeError("Backup archive size does not match its metadata")
    checksum = _sha256(archive)
    if checksum != str(metadata.get("sha256", "")):
        raise RuntimeError("Backup archive SHA-256 does not match its metadata")
    return metadata


def _forbidden_key_dirs(archive: Path) -> tuple[Path, ...]:
    dirs = [archive.parent]
    for name in ("BACKUP_DIR", "BACKUP_OFFSITE_DIR"):
        value = os.environ.get(name, "").strip()
        if value:
            dirs.append(Path(value))
    return tuple(dirs)


@contextmanager
def _plain_archive(archive: Path, metadata: dict, identity_file: str | Path | None = None):
    """Yield a readable dump: the archive itself, or a temporary decrypted copy on local storage."""
    if archive.suffix != ".age" and not metadata.get("encrypted"):
        yield archive
        return
    identity = identity_file or os.environ.get("BACKUP_AGE_IDENTITY_FILE", "").strip()
    if not identity:
        raise RuntimeError(
            "This backup is encrypted. Provide the private key file with --identity-file "
            "(or BACKUP_AGE_IDENTITY_FILE); it is never kept on the backup host."
        )
    staging = Path(os.environ.get("BACKUP_STAGING_DIR", "").strip() or tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="cardscanner-decrypt-", dir=staging) as tmp:
        plain = Path(tmp) / archive.name.removesuffix(".age")
        enc.decrypt_file(archive, plain, identity, forbidden_dirs=_forbidden_key_dirs(archive))
        expected = str(metadata.get("plaintext_sha256") or "")
        if expected and _sha256(plain) != expected:
            raise RuntimeError("Decrypted backup does not match the checksum recorded when it was created")
        yield plain


def _check_objects(dsn: str, env: dict[str, str], password: str = "") -> None:
    schemas = ",".join(f"('{s}')" for s in REQUIRED_SCHEMAS)
    tables = ",".join(f"('{s}','{t}')" for s, t in REQUIRED_TABLES)
    query = f"""
        WITH s(schema_name) AS (VALUES {schemas}),
             t(schema_name, table_name) AS (VALUES {tables})
        SELECT
          COALESCE((SELECT string_agg(x.schema_name, ', ') FROM s x
            WHERE NOT EXISTS (SELECT 1 FROM information_schema.schemata y WHERE y.schema_name=x.schema_name)), ''),
          COALESCE((SELECT string_agg(x.schema_name||'.'||x.table_name, ', ') FROM t x
            WHERE to_regclass(format('%I.%I',x.schema_name,x.table_name)) IS NULL), '');
    """
    out = _run(["psql", "-X", "--no-password", "-A", "-t", "-F", "|", "--dbname", dsn, "--command", query], env, password).stdout.strip()
    parts = out.split("|", 1)
    if len(parts) != 2:
        raise RuntimeError("Restore verification query returned an invalid result")
    missing = []
    if parts[0]:
        missing.append("schemas: " + parts[0])
    if parts[1]:
        missing.append("tables: " + parts[1])
    if missing:
        raise RuntimeError("Restored database is missing required " + "; ".join(missing))


def _check_consistency(target: str, env: dict[str, str], password: str, metadata: dict) -> dict:
    """Compare the restored database with what was recorded when the backup was made."""
    report: dict = {"row_counts_checked": False, "migration": None}
    recorded = metadata.get("row_counts")
    if not (metadata.get("row_counts_stable") and recorded):
        report["note"] = "row counts were not stable at backup time, so only structure was checked"
        return report
    state = _table_state(target, env, password)
    if state is None:
        raise RuntimeError("Could not read the restored database to compare row counts")
    differences = [
        f"{name}: backup had {recorded[name]}, restored has {state['tables'].get(name)}"
        for name in recorded if state["tables"].get(name) != recorded[name]
    ]
    if differences:
        raise RuntimeError("Restored data does not match the backup record: " + "; ".join(differences))
    recorded_migration = metadata.get("latest_migration")
    if recorded_migration and state["migration"] != recorded_migration:
        raise RuntimeError(
            f"Restored schema version {state['migration']!r} differs from the backup record {recorded_migration!r}"
        )
    report.update(row_counts_checked=True, migration=state["migration"], tables=state["tables"])
    return report


def verify_backup(archive_path: str | Path | None = None, backup_dir: str | Path | None = None, *,
                  identity_file: str | Path | None = None, isolated: bool = False) -> dict:
    """Restore the archive into a scratch database and check structure and recorded row counts.

    ``isolated`` is for a throwaway PostgreSQL server dedicated to testing (see
    postgres/docker-compose.restore-test.yml): the connection is a maintenance database and the
    configured-database identity checks, which protect a production server, do not apply.
    """
    archive = Path(archive_path).expanduser().resolve() if archive_path else latest_backup(backup_dir).resolve()
    metadata = _verify_archive_file(archive)
    with _credentials() as (dsn, env, database, _user, password):
        identity = _identity(dsn, env, password)
        expected_database = os.environ.get("CARD_SCANNER_POSTGRES_EXPECTED_DATABASE", "").strip()
        if expected_database and identity["database"] != expected_database:
            raise RuntimeError(
                "PostgreSQL backup verification safety check failed: "
                f"expected database {expected_database!r}, connected to {identity['database']!r}"
            )
        backup_identity = metadata.get("database_identity") or {}
        if not isolated and (identity["database"] != database or backup_identity.get("database") != database):
            raise RuntimeError("Backup database identity does not match the configured database")
        maintenance = _database_dsn(dsn, "postgres")
        scratch = "cardscanner_verify_" + uuid4().hex[:12]
        created = False
        removed = False
        consistency: dict = {}
        try:
            with _plain_archive(archive, metadata, identity_file) as plain:
                if metadata.get("toc_entries") is not None:
                    found = _toc_entries(plain, env, password)
                    if found != int(metadata["toc_entries"]):
                        raise RuntimeError("The dump's contents list does not match the backup record")
                _run(["createdb", "--no-password", f"--maintenance-db={maintenance}", "--template=template0", "--encoding=UTF8", scratch], env, password)
                created = True
                target = _database_dsn(dsn, scratch)
                _run(["pg_restore", "--no-password", "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges", "--dbname", target, str(plain)], env, password)
                _check_objects(target, env, password)
                consistency = _check_consistency(target, env, password, metadata)
        finally:
            if created:
                try:
                    _run(["dropdb", "--no-password", "--if-exists", "--force", f"--maintenance-db={maintenance}", scratch], env, password)
                    removed = True
                except Exception as exc:
                    raise RuntimeError(f"Could not remove temporary verification database {scratch}: {exc}") from exc
    return {
        "verified": True,
        "archive": archive.name,
        "database": database,
        "encrypted": bool(metadata.get("encrypted")),
        "archive_size_bytes": archive.stat().st_size,
        "sha256": str(metadata["sha256"]),
        "required_schemas": list(REQUIRED_SCHEMAS),
        "required_tables": [f"{s}.{t}" for s, t in REQUIRED_TABLES],
        "consistency": consistency,
        "temporary_database_removed": removed,
    }


def restore_backup(archive_path: str | Path | None, target_database: str, *, backup_dir: str | Path | None = None,
                   create_database: bool = False, identity_file: str | Path | None = None) -> dict:
    archive = Path(archive_path).expanduser().resolve() if archive_path else latest_backup(backup_dir).resolve()
    metadata = _verify_archive_file(archive)
    target_name = str(target_database).strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$-]{0,62}", target_name):
        raise ValueError("target database must be a valid PostgreSQL identifier (1-63 characters)")
    with _credentials() as (dsn, env, current_database, _user, password):
        expected_database = os.environ.get("CARD_SCANNER_POSTGRES_EXPECTED_DATABASE", "").strip()
        if expected_database and current_database != expected_database:
            raise RuntimeError(
                "PostgreSQL restore safety check failed: "
                f"expected configured database {expected_database!r}, connected to {current_database!r}"
            )
        if target_name == current_database:
            raise RuntimeError("Refusing to restore over the database configured in CARD_SCANNER_POSTGRES_DSN")
        # The DSN may intentionally point at a maintenance database during
        # disaster recovery when the original source database no longer exists.
        # The archive identity is recorded in the result, but is not required
        # to match the maintenance connection's database name.
        maintenance = _database_dsn(dsn, "postgres")
        target = _database_dsn(dsn, target_name)
        created = False
        completed = False
        consistency: dict = {}
        try:
            with _plain_archive(archive, metadata, identity_file) as plain:
                if create_database:
                    _run(["createdb", "--no-password", f"--maintenance-db={maintenance}", "--template=template0", "--encoding=UTF8", target_name], env, password)
                    created = True
                _run(["pg_restore", "--no-password", "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges", "--dbname", target, str(plain)], env, password)
                _check_objects(target, env, password)
                consistency = _check_consistency(target, env, password, metadata)
            completed = True
        finally:
            if created and not completed:
                _run(["dropdb", "--no-password", "--if-exists", "--force", f"--maintenance-db={maintenance}", target_name], env, password)
    return {
        "restored": True,
        "archive": archive.name,
        "target_database": target_name,
        "source_database": str((metadata.get("database_identity") or {}).get("database") or ""),
        "encrypted": bool(metadata.get("encrypted")),
        "archive_size_bytes": archive.stat().st_size,
        "sha256": str(metadata["sha256"]),
        "required_schemas": list(REQUIRED_SCHEMAS),
        "required_tables": [f"{s}.{t}" for s, t in REQUIRED_TABLES],
        "consistency": consistency,
    }


def _safe_members(tar: tarfile.TarFile, dest: Path):
    """Yield only plain files and folders that stay inside ``dest`` (no links, devices, '..' or absolute names)."""
    root = dest.resolve()
    for member in tar.getmembers():
        name = member.name
        if not (member.isfile() or member.isdir()):
            raise RuntimeError(f"Refusing to extract unsupported archive entry type: {name!r}")
        parts = Path(name).parts
        if name.startswith(("/", "\\")) or ".." in parts or (parts and re.match(r"^[A-Za-z]:", parts[0])):
            raise RuntimeError(f"Refusing to extract an unsafe path from the archive: {name!r}")
        target = (root / name).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise RuntimeError(f"Refusing to extract outside the destination: {name!r}") from None
        yield member


def restore_app_data(archive_path: str | Path, destination: str | Path, *, identity_file: str | Path | None = None) -> dict:
    """Unpack an application-data archive into a new, empty folder (never over live data)."""
    archive = Path(archive_path).expanduser().resolve()
    dest = Path(destination).expanduser()
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError("The destination folder must be empty; extract elsewhere and move files in after checking them")
    metadata = _verify_archive_file(archive)
    if metadata.get("kind") != "application-data":
        raise RuntimeError("This is not an application-data archive")
    dest.mkdir(parents=True, exist_ok=True)
    with _plain_archive(archive, metadata, identity_file) as plain:
        with tarfile.open(plain, "r:gz") as tar:
            members = list(_safe_members(tar, dest))
            extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tar.extractall(dest, members=members, **extra)  # noqa: S202 - members validated above
    return {"restored": True, "archive": archive.name, "destination": str(dest), "files": int(metadata.get("file_count", 0))}


def verify_main() -> int:
    parser = argparse.ArgumentParser(description="Verify a PostgreSQL backup by restoring it into a temporary database.")
    parser.add_argument("archive", nargs="?")
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--identity-file", help="Private age key file for encrypted backups (kept off the backup host)")
    parser.add_argument("--isolated", action="store_true", help="The DSN points at a throwaway PostgreSQL server used only for restore tests")
    args = parser.parse_args()
    try:
        result = verify_backup(args.archive, args.backup_dir, identity_file=args.identity_file, isolated=args.isolated)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {enc.redact(str(exc))}")
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def restore_main() -> int:
    parser = argparse.ArgumentParser(description="Restore a PostgreSQL backup (or an application-data archive) into a NEW location.")
    parser.add_argument("--backup")
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--target-database")
    parser.add_argument("--create-database", action="store_true")
    parser.add_argument("--identity-file", help="Private age key file for encrypted backups (kept off the backup host)")
    parser.add_argument("--app-data-archive", help="Restore an application-data archive instead of a database")
    parser.add_argument("--app-data-dest", help="Empty folder to extract the application-data archive into")
    args = parser.parse_args()
    try:
        if args.app_data_archive:
            if not args.app_data_dest:
                parser.error("--app-data-dest is required with --app-data-archive")
            result = restore_app_data(args.app_data_archive, args.app_data_dest, identity_file=args.identity_file)
        else:
            if not args.target_database:
                parser.error("--target-database is required")
            result = restore_backup(args.backup, args.target_database, backup_dir=args.backup_dir, create_database=args.create_database, identity_file=args.identity_file)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {enc.redact(str(exc))}")
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
