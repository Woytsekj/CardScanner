"""Backup encryption, key handling, retention, offsite copy and consistency checks (#81).

Encryption tests use the real ``age`` program and are skipped where it is not
installed (it is in the backup image and installed in CI). Everything uses
synthetic data in temporary folders; no real database or backup is touched.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

import postgres.backup_encryption as enc
import postgres.backup_keys as backup_keys
import postgres.postgres_backup as pb

ROOT = Path(__file__).resolve().parents[1]
DSN = "postgresql://cardscanner:Sup3r%3Asecret%5Cpw@db.example.test:5432/cardscanner"
PASSWORD_IN_DSN = "Sup3r:secret\\pw"
NEEDS_AGE = unittest.skipUnless(enc.age_available(), "age is not installed")
POSIX = os.name == "posix"


def counts_output(value: int = 3, migration: str = "0018_audit_log.sql") -> str:
    lines = [f"{s}.{t}|{value}" for s, t in pb.REQUIRED_TABLES] + [f"migration|{migration}"]
    return "\n".join(lines) + "\n"


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cs-backup-protect-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backups = self.root / "backups"
        self.keys = self.root / "keys"
        self.keys.mkdir()
        self.data = self.root / "data"
        patcher = mock.patch.dict(os.environ, {
            "CARD_SCANNER_POSTGRES_DSN": DSN,
            "CARD_SCANNER_POSTGRES_EXPECTED_DATABASE": "cardscanner",
            "DATA_DIR": str(self.data),
            "BACKUP_STAGING_DIR": str(self.root / "staging"),
        }, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("BACKUP_AGE_RECIPIENTS", "BACKUP_AGE_RECIPIENTS_FILE", "BACKUP_REQUIRE_ENCRYPTION",
                     "BACKUP_OFFSITE_DIR", "BACKUP_RETENTION_DAYS", "BACKUP_INCLUDE_APP_DATA",
                     "BACKUP_APP_DATA_PATHS", "BACKUP_AGE_IDENTITY_FILE", "BACKUP_DIR"):
            os.environ.pop(name, None)
        (self.root / "staging").mkdir()
        self.commands: list[list[str]] = []
        self.dump_paths: list[Path] = []

    def keypair(self) -> tuple[str, Path]:
        identity = self.keys / f"id-{len(list(self.keys.iterdir()))}.key"
        with mock.patch.object(enc, "find_git_root", return_value=None):
            recipient = enc.generate_keypair(identity)
        return recipient, identity

    def fake_run(self, dump_bytes: bytes = b"synthetic-dump-bytes-0123456789", counts=counts_output):
        def run(args, env, password=""):
            self.commands.append(list(args))
            if args[0] == "psql" and "current_database()" in args[-1]:
                return CompletedProcess(args, 0, "cardscanner|cardscanner|17.5\n", "")
            if args[0] == "psql" and "information_schema" in args[-1]:
                return CompletedProcess(args, 0, "|\n", "")
            if args[0] == "psql":
                return CompletedProcess(args, 0, counts(), "")
            if args[0] == "pg_dump" and "--version" in args:
                return CompletedProcess(args, 0, "pg_dump (PostgreSQL) 17.5\n", "")
            if args[0] == "pg_dump":
                target = Path(args[args.index("--file") + 1])
                self.dump_paths.append(target)
                target.write_bytes(dump_bytes)
                return CompletedProcess(args, 0, "", "")
            if args[0] == "pg_restore" and "--list" in args:
                return CompletedProcess(args, 0, ";\n1; 1 SCHEMA - app x\n2; 1 TABLE app users x\n", "")
            if args[0] in {"createdb", "pg_restore", "dropdb"}:
                return CompletedProcess(args, 0, "", "")
            raise AssertionError(args)
        return run

    def make(self, **kwargs) -> Path:
        with mock.patch.object(pb, "_run", side_effect=self.fake_run()):
            return pb.create_backup(self.backups, timezone_name="UTC", **kwargs)


@NEEDS_AGE
class EncryptionTests(BackupTestCase):
    def test_round_trip_with_the_documented_key_handling(self):
        recipient, identity = self.keypair()
        source = self.root / "plain.bin"
        source.write_bytes(b"collection data " * 1000)
        sealed = self.root / "plain.bin.age"
        enc.encrypt_file(source, sealed, [recipient])
        self.assertNotIn(b"collection data", sealed.read_bytes())
        opened = self.root / "opened.bin"
        enc.decrypt_file(sealed, opened, identity)
        self.assertEqual(opened.read_bytes(), source.read_bytes())

    def test_the_wrong_key_cannot_open_it_and_leaves_no_output(self):
        recipient, _ = self.keypair()
        _, other_identity = self.keypair()
        source = self.root / "p"
        source.write_bytes(b"secret")
        sealed = self.root / "p.age"
        enc.encrypt_file(source, sealed, [recipient])
        out = self.root / "out"
        with self.assertRaisesRegex(enc.BackupEncryptionError, "wrong key"):
            enc.decrypt_file(sealed, out, other_identity)
        self.assertFalse(out.exists())

    def test_two_recipients_either_can_decrypt(self):
        r1, i1 = self.keypair()
        r2, i2 = self.keypair()
        source = self.root / "p"
        source.write_bytes(b"shared")
        sealed = self.root / "p.age"
        enc.encrypt_file(source, sealed, [r1, r2])
        for identity in (i1, i2):
            out = self.root / f"o{identity.name}"
            enc.decrypt_file(sealed, out, identity)
            self.assertEqual(out.read_bytes(), b"shared")

    def test_key_generation_refuses_backup_folders_git_checkouts_and_overwrites(self):
        self.backups.mkdir()
        with self.assertRaisesRegex(enc.BackupEncryptionError, "backup directory"):
            enc.generate_keypair(self.backups / "k.key", forbidden_dirs=(self.backups,))
        with self.assertRaisesRegex(enc.BackupEncryptionError, "Git repository"):
            enc.generate_keypair(ROOT / "tmp-should-not-exist.key")
        self.assertFalse((ROOT / "tmp-should-not-exist.key").exists())
        _, identity = self.keypair()
        with self.assertRaisesRegex(enc.BackupEncryptionError, "overwrite"):
            enc.generate_keypair(identity)

    @unittest.skipUnless(POSIX, "POSIX permissions")
    def test_private_key_file_is_owner_only(self):
        _, identity = self.keypair()
        self.assertEqual(stat.S_IMODE(identity.stat().st_mode), 0o600)

    def test_a_private_key_stored_in_the_backup_folder_is_refused(self):
        recipient, identity = self.keypair()
        self.backups.mkdir()
        beside = self.backups / "oops.key"
        beside.write_bytes(identity.read_bytes())
        source = self.root / "p"
        source.write_bytes(b"x")
        sealed = self.root / "p.age"
        enc.encrypt_file(source, sealed, [recipient])
        with self.assertRaisesRegex(enc.BackupEncryptionError, "inside a backup directory"):
            enc.decrypt_file(sealed, self.root / "o", beside, forbidden_dirs=(self.backups,))

    def test_key_cli_prints_only_the_public_recipient(self):
        out = io.StringIO()
        target = self.keys / "cli.key"
        with mock.patch.object(enc, "find_git_root", return_value=None), contextlib.redirect_stdout(out):
            code = backup_keys.main(["generate", "--out", str(target)])
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("BACKUP_AGE_RECIPIENTS=age1", text)
        self.assertNotIn("AGE-SECRET-KEY", text)
        self.assertNotIn("AGE-SECRET-KEY", "".join(text))
        self.assertIn("AGE-SECRET-KEY", target.read_text())

    def test_backup_is_encrypted_and_plaintext_never_reaches_the_backup_folder(self):
        recipient, identity = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        archive = self.make()
        self.assertTrue(archive.name.endswith(".dump.age"))
        self.assertNotIn(b"synthetic-dump-bytes", archive.read_bytes())
        self.assertEqual([p for p in self.backups.rglob("*") if p.is_file() and p.suffix == ".dump"], [])
        for staged in self.dump_paths:
            self.assertFalse(str(staged).startswith(str(self.backups)), "the readable dump must be staged on local storage")
        info = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())
        self.assertTrue(info["encrypted"])
        self.assertEqual(info["sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
        self.assertEqual(info["plaintext_sha256"], hashlib.sha256(b"synthetic-dump-bytes-0123456789").hexdigest())
        self.assertNotIn(recipient, json.dumps(info))
        # nothing readable is left in the staging area either
        self.assertEqual(list((self.root / "staging").iterdir()), [])

    @unittest.skipUnless(POSIX, "POSIX permissions")
    def test_archives_and_sidecars_are_owner_only(self):
        recipient, _ = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        archive = self.make()
        for path in (archive, archive.with_suffix(archive.suffix + ".json")):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        self.assertEqual(stat.S_IMODE(self.backups.stat().st_mode), 0o700)

    def test_verify_decrypts_with_the_key_and_refuses_without_or_with_the_wrong_one(self):
        recipient, identity = self.keypair()
        _, wrong = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        archive = self.make()
        with mock.patch.object(pb, "_run", side_effect=self.fake_run()):
            with self.assertRaisesRegex(RuntimeError, "encrypted"):
                pb.verify_backup(archive)
            with self.assertRaisesRegex(enc.BackupEncryptionError, "wrong key"):
                pb.verify_backup(archive, identity_file=wrong)
            self.commands.clear()
            result = pb.verify_backup(archive, identity_file=identity)
        self.assertTrue(result["verified"] and result["encrypted"])
        restore = [c for c in self.commands if c[0] == "pg_restore" and "--list" not in c][0]
        self.assertFalse(str(restore[-1]).startswith(str(self.backups)), "restore reads the temporary decrypted copy")
        self.assertEqual(list((self.root / "staging").iterdir()), [])

    def test_a_key_kept_beside_the_backups_is_refused_by_verify(self):
        recipient, identity = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        archive = self.make()
        beside = self.backups / "leaked.key"
        beside.write_bytes(identity.read_bytes())
        with mock.patch.object(pb, "_run", side_effect=self.fake_run()):
            with self.assertRaisesRegex(enc.BackupEncryptionError, "inside a backup directory"):
                pb.verify_backup(archive, identity_file=beside)

    def test_logs_and_errors_never_show_the_dsn_password_or_keys(self):
        recipient, identity = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            archive = self.make()
            with mock.patch.object(pb, "_run", side_effect=self.fake_run()):
                pb.verify_backup(archive, identity_file=identity)
        text = out.getvalue() + err.getvalue()
        for secret in (PASSWORD_IN_DSN, "Sup3r", "AGE-SECRET-KEY", identity.read_text().splitlines()[-1], DSN):
            self.assertNotIn(secret, text)

    def test_encrypted_application_data_round_trip(self):
        recipient, identity = self.keypair()
        os.environ["BACKUP_AGE_RECIPIENTS"] = recipient
        covers = self.data / "deck_covers"
        covers.mkdir(parents=True)
        (covers / "a.png").write_bytes(b"PNGDATA-A")
        self.make()
        app_archive = next(self.backups.glob("cardscanner_appdata_*.tar.gz.age"))
        self.assertNotIn(b"PNGDATA", app_archive.read_bytes())
        dest = self.root / "restored"
        result = pb.restore_app_data(app_archive, dest, identity_file=identity)
        self.assertEqual(result["files"], 1)
        self.assertEqual((dest / "deck_covers" / "a.png").read_bytes(), b"PNGDATA-A")


class PlanningTests(BackupTestCase):
    def test_required_encryption_refuses_before_touching_the_database(self):
        os.environ["BACKUP_REQUIRE_ENCRYPTION"] = "1"
        with mock.patch.object(pb, "_run") as run:
            with self.assertRaisesRegex(RuntimeError, "plaintext backup"):
                pb.create_backup(self.backups, timezone_name="UTC")
        run.assert_not_called()

    def test_offsite_copy_of_plaintext_needs_an_explicit_opt_in(self):
        os.environ["BACKUP_OFFSITE_DIR"] = str(self.root / "offsite")
        with mock.patch.object(pb, "_run") as run:
            with self.assertRaisesRegex(RuntimeError, "not encrypted"):
                pb.create_backup(self.backups, timezone_name="UTC")
        run.assert_not_called()

    def test_a_secret_key_in_the_recipient_setting_is_rejected(self):
        os.environ["BACKUP_AGE_RECIPIENTS"] = "AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ"
        with self.assertRaisesRegex(enc.BackupEncryptionError, "SECRET age key"):
            pb._settings()

    def test_recipient_file_supports_comments_and_rejects_garbage(self):
        good = "age1" + "q" * 58
        path = self.root / "recipients.txt"
        path.write_text(f"# offline key\n{good}  # primary\n\n", encoding="utf-8")
        self.assertEqual(enc.parse_recipients("", str(path)), [good])
        path.write_text("not-a-key\n", encoding="utf-8")
        with self.assertRaises(enc.BackupEncryptionError):
            enc.parse_recipients("", str(path))

    def test_plain_backup_still_works_and_is_labelled_unencrypted(self):
        archive = self.make()
        info = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())
        self.assertFalse(info["encrypted"])
        self.assertEqual(info["toc_entries"], 2)
        self.assertTrue(info["row_counts_stable"])
        self.assertEqual(info["latest_migration"], "0018_audit_log.sql")

    def test_unstable_counts_are_recorded_as_such(self):
        states = iter([counts_output(3), counts_output(4)])

        def run(args, env, password=""):
            if args[0] == "psql" and "current_database()" not in args[-1]:
                return CompletedProcess(args, 0, next(states), "")
            return self.fake_run()(args, env, password)

        with mock.patch.object(pb, "_run", side_effect=run):
            archive = pb.create_backup(self.backups, timezone_name="UTC")
        info = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())
        self.assertFalse(info["row_counts_stable"])
        self.assertIsNone(info["row_counts"])


class RetentionTests(BackupTestCase):
    def make_set(self, stamp: str, age_days: float, with_app=True) -> list[Path]:
        self.backups.mkdir(exist_ok=True)
        names = [f"cardscanner_postgres_{stamp}.dump", f"cardscanner_postgres_{stamp}.dump.json"]
        if with_app:
            names += [f"cardscanner_appdata_{stamp}.tar.gz", f"cardscanner_appdata_{stamp}.tar.gz.json"]
        files = []
        for name in names:
            path = self.backups / name
            path.write_bytes(b"x")
            mtime = time.time() - age_days * 86400
            os.utime(path, (mtime, mtime))
            files.append(path)
        return files

    def test_count_based_retention_removes_whole_sets_and_keeps_the_newest(self):
        sets = {d: self.make_set(f"s{d}", d) for d in (1, 2, 3, 4)}
        removed = pb._prune(self.backups, 2)
        self.assertEqual(sorted(removed), ["s3", "s4"])
        for day in (1, 2):
            self.assertTrue(all(p.exists() for p in sets[day]))
        for day in (3, 4):
            self.assertFalse(any(p.exists() for p in sets[day]))

    def test_the_newest_set_is_never_removed_even_with_retention_zero(self):
        sets = {d: self.make_set(f"s{d}", d) for d in (1, 2)}
        pb._prune(self.backups, 0)
        self.assertTrue(all(p.exists() for p in sets[1]))
        self.assertFalse(any(p.exists() for p in sets[2]))

    def test_age_based_retention_keeps_recent_sets_beyond_the_count(self):
        sets = {d: self.make_set(f"s{d}", d) for d in (1, 3, 10, 40)}
        pb._prune(self.backups, 1, retention_days=14)
        self.assertTrue(all(p.exists() for p in sets[1] + sets[3] + sets[10]))
        self.assertFalse(any(p.exists() for p in sets[40]))

    def test_files_that_are_not_ours_are_never_touched(self):
        self.make_set("s1", 1)
        self.make_set("s9", 9)
        foreign = [self.backups / "notes.txt", self.backups / "cardscanner_postgres_keep.txt", self.backups / "other.dump"]
        for path in foreign:
            path.write_bytes(b"mine")
            os.utime(path, (1, 1))
        pb._prune(self.backups, 1)
        self.assertTrue(all(p.exists() for p in foreign))

    @unittest.skipUnless(POSIX, "symlinks")
    def test_symlinks_are_not_followed_or_deleted(self):
        self.make_set("s1", 1)
        victim = self.root / "precious.txt"
        victim.write_bytes(b"keep me")
        os.utime(victim, (1, 1))  # an old target makes the link look expired if it were followed
        link = self.backups / "cardscanner_postgres_s9.dump"
        link.symlink_to(victim)
        pb._prune(self.backups, 1)
        self.assertTrue(victim.exists())
        self.assertTrue(link.is_symlink())

    def test_retention_is_configurable_from_the_environment(self):
        os.environ["BACKUP_RETENTION_DAYS"] = "30"
        self.assertEqual(pb._settings()["retention_days"], 30)
        os.environ["BACKUP_RETENTION_DAYS"] = "junk"
        self.assertEqual(pb._settings()["retention_days"], 0)


class OffsiteAndAppDataTests(BackupTestCase):
    def test_offsite_copy_is_made_pruned_and_private(self):
        offsite = self.root / "offsite"
        os.environ["BACKUP_OFFSITE_DIR"] = str(offsite)
        os.environ["BACKUP_OFFSITE_ALLOW_PLAINTEXT"] = "1"
        archive = self.make(retention=1)
        copy = offsite / archive.name
        self.assertEqual(copy.read_bytes(), archive.read_bytes())
        self.assertTrue((offsite / (archive.name + ".json")).exists())
        if POSIX:
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in offsite.iterdir() if p.name.startswith(".incoming-")], [])

    def test_offsite_failure_is_reported_but_the_primary_backup_survives(self):
        os.environ["BACKUP_OFFSITE_DIR"] = str(self.root / "offsite")
        os.environ["BACKUP_OFFSITE_ALLOW_PLAINTEXT"] = "1"
        with mock.patch.object(pb, "_copy_offsite", side_effect=OSError("share unavailable")):
            with self.assertRaisesRegex(RuntimeError, "offsite copy failed"):
                self.make()
        self.assertEqual(len(list(self.backups.glob("cardscanner_postgres_*.dump"))), 1)

    def test_application_data_archive_contains_uploads_only_and_skips_links(self):
        covers = self.data / "deck_covers"
        covers.mkdir(parents=True)
        (covers / "one.png").write_bytes(b"1")
        (self.data / ".env").write_text("SESSION_SECRET=do-not-archive")
        (self.data / "scryfall_default_cards.jsonl.gz").write_bytes(b"big regenerable")
        if POSIX:
            (covers / "link").symlink_to(self.data / ".env")
        self.make()
        app_archive = next(self.backups.glob("cardscanner_appdata_*.tar.gz"))
        with tarfile.open(app_archive) as tar:
            names = tar.getnames()
        self.assertIn("deck_covers/one.png", names)
        self.assertFalse(any("env" in n or "scryfall" in n or n.endswith("link") for n in names))
        info = json.loads(app_archive.with_suffix(app_archive.suffix + ".json").read_text())
        self.assertEqual(info["included_folders"], ["deck_covers"])
        dest = self.root / "restored"
        pb.restore_app_data(app_archive, dest)
        self.assertEqual((dest / "deck_covers" / "one.png").read_bytes(), b"1")

    def test_application_data_can_be_switched_off(self):
        (self.data / "deck_covers").mkdir(parents=True)
        (self.data / "deck_covers" / "x.png").write_bytes(b"1")
        os.environ["BACKUP_INCLUDE_APP_DATA"] = "0"
        self.make()
        self.assertEqual(list(self.backups.glob("cardscanner_appdata_*")), [])

    def test_unsafe_data_paths_in_the_setting_are_rejected(self):
        for bad in ("../etc", "/etc", "a/../../b"):
            os.environ["BACKUP_APP_DATA_PATHS"] = bad
            with self.assertRaises(RuntimeError):
                pb._settings()

    def test_extraction_refuses_traversal_links_and_non_empty_destinations(self):
        covers = self.data / "deck_covers"
        covers.mkdir(parents=True)
        (covers / "a.png").write_bytes(b"1")
        self.make()
        good = next(self.backups.glob("cardscanner_appdata_*.tar.gz"))
        busy = self.root / "busy"
        busy.mkdir()
        (busy / "existing").write_text("x")
        with self.assertRaisesRegex(RuntimeError, "empty"):
            pb.restore_app_data(good, busy)

        for member_name, kind in (("../escape.txt", "file"), ("/abs.txt", "file"), ("deck_covers/l", "symlink")):
            evil = self.backups / "cardscanner_appdata_evil.tar.gz"
            evil.unlink(missing_ok=True)
            with tarfile.open(evil, "w:gz") as tar:
                info = tarfile.TarInfo(member_name)
                if kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    tar.addfile(info)
                else:
                    payload = b"pwn"
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            sidecar = evil.with_suffix(evil.suffix + ".json")
            sidecar.write_text(json.dumps({
                "kind": "application-data", "archive_size_bytes": evil.stat().st_size,
                "sha256": hashlib.sha256(evil.read_bytes()).hexdigest(),
            }))
            dest = self.root / f"out-{abs(hash(member_name))}"
            with self.assertRaisesRegex(RuntimeError, "unsafe|unsupported|outside"):
                pb.restore_app_data(evil, dest)
            self.assertFalse((self.root / "escape.txt").exists())


class ConsistencyAndRedactionTests(BackupTestCase):
    def recorded(self, **over):
        meta = {"row_counts_stable": True, "row_counts": {f"{s}.{t}": 3 for s, t in pb.REQUIRED_TABLES},
                "latest_migration": "0018_audit_log.sql"}
        meta.update(over)
        return meta

    def check(self, meta, output):
        with mock.patch.object(pb, "_run", return_value=CompletedProcess([], 0, output, "")):
            return pb._check_consistency("postgresql://x@h/db", {}, "", meta)

    def test_matching_restore_passes(self):
        report = self.check(self.recorded(), counts_output(3))
        self.assertTrue(report["row_counts_checked"])

    def test_missing_rows_are_detected(self):
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.check(self.recorded(), counts_output(2))

    def test_schema_version_mismatch_is_detected(self):
        with self.assertRaisesRegex(RuntimeError, "schema version"):
            self.check(self.recorded(), counts_output(3, "0017_session_revocation.sql"))

    def test_unstable_counts_are_not_compared(self):
        report = self.check(self.recorded(row_counts_stable=False, row_counts=None), counts_output(99))
        self.assertFalse(report["row_counts_checked"])

    def test_dump_contents_list_mismatch_stops_verification(self):
        archive = self.make()
        info_path = archive.with_suffix(archive.suffix + ".json")
        info = json.loads(info_path.read_text())
        info["toc_entries"] = 99
        info_path.write_text(json.dumps(info))
        with mock.patch.object(pb, "_run", side_effect=self.fake_run()):
            with self.assertRaisesRegex(RuntimeError, "contents list"):
                pb.verify_backup(archive)

    def test_isolated_mode_accepts_a_maintenance_database(self):
        archive = self.make()
        os.environ["CARD_SCANNER_POSTGRES_DSN"] = "postgresql://restore_test:pw@restore-db:5432/postgres"
        os.environ["CARD_SCANNER_POSTGRES_EXPECTED_DATABASE"] = "postgres"

        def run(args, env, password=""):
            if args[0] == "psql" and "current_database()" in args[-1]:
                return CompletedProcess(args, 0, "postgres|restore_test|17.5\n", "")
            return self.fake_run()(args, env, password)

        with mock.patch.object(pb, "_run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "identity does not match"):
                pb.verify_backup(archive)
            self.assertTrue(pb.verify_backup(archive, isolated=True)["verified"])

    def test_redaction_scrubs_dsn_passwords_assignments_and_age_keys(self):
        text = (
            "connection to postgresql://cardscanner:hunter2@db:5432/x failed; password=hunter2; "
            "PGPASSWORD: hunter2 key AGE-SECRET-KEY-1ABCDEFGHJKLMNPQRSTUVWXYZ0123456789ABCDEFGHJKLMNPQ"
        )
        out = enc.redact(text, "hunter2")
        self.assertNotIn("hunter2", out)
        self.assertNotIn("AGE-SECRET-KEY-1ABC", out)

    def test_a_failing_tool_does_not_echo_the_password_in_the_error(self):
        script = "import sys; sys.stderr.write('auth failed for password hunter2 at postgresql://u:hunter2@h/d'); sys.exit(2)"
        with self.assertRaises(RuntimeError) as caught:
            pb._run([sys.executable, "-c", script], os.environ.copy(), "hunter2")
        self.assertNotIn("hunter2", str(caught.exception))


class PostQuantumRecipientTests(unittest.TestCase):
    def test_parser_accepts_classic_and_hybrid_native_recipients(self):
        classic = "age1" + "q" * 58
        hybrid = "age1pq1" + "q" * 1952

        self.assertEqual(enc.parse_recipients(classic), [classic])
        self.assertEqual(enc.parse_recipients(hybrid), [hybrid])
        self.assertEqual(len(hybrid), 1959)

    def test_parser_rejects_malformed_hybrid_recipients(self):
        invalid = (
            "age1pq1" + "q" * 1951,  # truncated
            "age1pq1" + "i" * 1952,  # invalid Bech32 character
        )
        for recipient in invalid:
            with self.subTest(length=len(recipient)):
                with self.assertRaises(enc.BackupEncryptionError):
                    enc.parse_recipients(recipient)

    def test_parser_rejects_mixed_classic_and_hybrid_recipients(self):
        classic = "age1" + "q" * 58
        hybrid = "age1pq1" + "q" * 1952

        with self.assertRaisesRegex(enc.BackupEncryptionError, "cannot be mixed"):
            enc.parse_recipients(classic + " " + hybrid)

    def test_post_quantum_private_identity_is_redacted(self):
        # Construct the test identity dynamically so no key-like value is
        # committed into the repository.
        identity = "AGE-SECRET-KEY-PQ-1" + "A" * 100
        cleaned = enc.redact("key=" + identity)

        self.assertNotIn(identity, cleaned)
        self.assertNotIn("AGE-SECRET-KEY-PQ-1", cleaned)
        self.assertIn("[redacted-age-key]", cleaned)


class RepositoryHygieneTests(unittest.TestCase):
    # A real age secret key is the prefix plus 58 characters; source code that merely
    # mentions the prefix (for example to redact it) must not trip the scan.
    KEY = __import__("re").compile(r"AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{20,}")

    def test_the_scan_pattern_matches_a_real_looking_key_but_not_prose(self):
        self.assertTrue(self.KEY.search("AGE-SECRET-KEY-1" + "Q" * 58))
        self.assertTrue(self.KEY.search("AGE-SECRET-KEY-PQ-1" + "Q" * 100))
        self.assertFalse(self.KEY.search("redacts AGE-SECRET-KEY-1[0-9A-Z]{20,} patterns"))
        self.assertFalse(self.KEY.search("AGE-SECRET-KEY-1"))

    def test_no_private_key_material_is_committed(self):
        try:
            listing = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git is not available")
        offenders = []
        for name in filter(None, listing):
            path = ROOT / name
            if not path.is_file() or path.stat().st_size > 2_000_000:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if self.KEY.search(text) and not name.startswith("tests/"):
                offenders.append(name)
        self.assertEqual(offenders, [])

    def test_restore_verification_network_uses_a_fixed_internal_subnet(self):
        compose = (ROOT / "postgres/docker-compose.restore-test.yml").read_text(encoding="utf-8")
        network_section = compose.split("\nnetworks:\n", 1)[1]
        self.assertIn("  isolated:\n", network_section)
        self.assertIn("    internal: true\n", network_section)
        self.assertIn("        - subnet: 10.252.0.0/24\n", network_section)

    def test_key_and_backup_file_types_are_ignored_by_git(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in ("*.agekey", "*.age", "*.dump"):
            self.assertIn(pattern, ignored)


if __name__ == "__main__":
    unittest.main()
