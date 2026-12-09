"""Tests for WP02: database connection, migrations, backups.

Each test runs against a fresh ``$BR_HOME`` in a temporary directory.  The
tests use the real ``0001_init.sql`` shipped with the package: a copy for the
"only this migration" scenarios and the package folder itself elsewhere.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from brokerrights import db, paths
from brokerrights.errors import SafetyRefusal

from .helpers import clean_env

MIGRATIONS_DIR = Path(db.__file__).resolve().parent / "migrations"
INIT_SQL = MIGRATIONS_DIR / "0001_init.sql"

# The 21 tables of PLAN.md section 5, in alphabetical order.
TABLE_NAMES = [
    "actions",
    "authorities",
    "broker_contacts",
    "broker_sources",
    "brokers",
    "cases",
    "complaints",
    "consents",
    "deadlines",
    "human_tasks",
    "incidents",
    "list_health_events",
    "messages",
    "meta",
    "receipts",
    "requests",
    "rule_proposals",
    "runs",
    "sample_reviews",
    "subject_identifiers",
    "subjects",
]

NOW = "2026-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def temp_home():
    """Fresh temporary home with a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home)):
            yield home


def copy_init_sql(folder: Path) -> Path:
    """Copy ``0001_init.sql`` into *folder* and return the copy."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / INIT_SQL.name
    target.write_bytes(INIT_SQL.read_bytes())
    return target


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row[0] for row in rows}


def backup_files(home: Path) -> list[Path]:
    folder = home / db.BACKUP_FOLDER
    if not folder.is_dir():
        return []
    return sorted(folder.iterdir())


def add_broker(conn: sqlite3.Connection, broker_id: str = "b-example") -> str:
    conn.execute(
        "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, "
        "first_seen, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (broker_id, "Example Broker", '["example.net"]', "in_scope", "test", NOW, NOW),
    )
    return broker_id


def add_subject(
    conn: sqlite3.Connection, label: str = "me", full_name: str = "Pessoa Exemplo"
) -> int:
    cursor = conn.execute(
        "INSERT INTO subjects (label, full_name, country, mandate, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (label, full_name, "PT", "self", NOW),
    )
    return int(cursor.lastrowid)


def add_case(
    conn: sqlite3.Connection,
    subject_id: int,
    broker_id: str,
    ref: str = "BR-ABCD2345",
) -> int:
    cursor = conn.execute(
        "INSERT INTO cases (ref, subject_id, broker_id, stage, opened_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (ref, subject_id, broker_id, "new", NOW, NOW),
    )
    return int(cursor.lastrowid)


def add_request(
    conn: sqlite3.Connection,
    case_id: int,
    subject_id: int,
    broker_id: str,
    ref: str,
    parent_ref: str = "",
) -> None:
    conn.execute(
        "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, "
        "parent_ref, language, template_id, template_sha256, state, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ref,
            case_id,
            subject_id,
            broker_id,
            "access",
            1,
            parent_ref,
            "en",
            "en/access",
            "0" * 64,
            "planned",
            NOW,
            NOW,
        ),
    )


def add_task(
    conn: sqlite3.Connection,
    case_id: int,
    broker_id: str,
    task_key: str,
    status: str = "open",
) -> None:
    conn.execute(
        "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, "
        "payload_json, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("review_reply", case_id, broker_id, task_key, "{}", status, NOW),
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDatabase(unittest.TestCase):
    """WP02: connect, migrate, backup, integrity, meta, CHECKSUMS."""

    def test_migrate_creates_21_tables_and_sets_user_version(self):
        # PLAN.md WP02 test 1.
        with temp_home() as home:
            folder = home.parent / "only-init"
            copy_init_sql(folder)

            conn = db.connect()
            try:
                applied = db.migrate(conn, migrations_dir=folder)

                self.assertEqual(applied, [1])
                self.assertEqual(user_version(conn), 1)
                self.assertEqual(table_names(conn), set(TABLE_NAMES))

                # The package folder may gain migrations later: the version
                # must become the highest number present, not always 1.
                db.migrate(conn)
                highest = max(
                    int(path.name[:4])
                    for path in MIGRATIONS_DIR.iterdir()
                    if path.name[:4].isdigit() and path.name.endswith(".sql")
                )
                self.assertEqual(user_version(conn), highest)
            finally:
                conn.close()

    def test_second_migrate_applies_nothing_and_makes_no_backup(self):
        # PLAN.md WP02 test 2.
        with temp_home() as home:
            folder = home.parent / "only-init"
            copy_init_sql(folder)

            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn, migrations_dir=folder), [1])
                first_run = backup_files(home)
                self.assertEqual(len(first_run), 1)
                self.assertIn("pre-0001", first_run[0].name)

                self.assertEqual(db.migrate(conn, migrations_dir=folder), [])
                self.assertEqual(user_version(conn), 1)
                self.assertEqual(
                    [path.name for path in backup_files(home)],
                    [path.name for path in first_run],
                )
            finally:
                conn.close()

    def test_bad_migration_rolls_back_and_leaves_pre_backup(self):
        # PLAN.md WP02 test 3.
        with temp_home() as home:
            folder = home.parent / "with-bad"
            copy_init_sql(folder)
            (folder / "0002_bad.sql").write_text(
                "CREATE TABLE bad_table (id INTEGER PRIMARY KEY);\n"
                "THIS IS NOT VALID SQL;\n",
                encoding="utf-8",
            )

            conn = db.connect()
            try:
                with self.assertRaises(SafetyRefusal) as caught:
                    db.migrate(conn, migrations_dir=folder)

                self.assertIn("0002", str(caught.exception))
                self.assertEqual(user_version(conn), 1)
                self.assertNotIn("bad_table", table_names(conn))

                backups = [
                    path for path in backup_files(home) if "pre-0002" in path.name
                ]
                self.assertEqual(len(backups), 1, backups)
                self.assertGreater(backups[0].stat().st_size, 0)

                # The backup must be the state *before* 0002: version 1.
                copy = sqlite3.connect(str(backups[0]))
                try:
                    self.assertEqual(user_version(copy), 1)
                    self.assertNotIn("bad_table", table_names(copy))
                finally:
                    copy.close()
            finally:
                conn.close()

    def test_requests_unique_key(self):
        # PLAN.md WP02 test 4.
        with temp_home() as home:
            conn = db.connect()
            try:
                db.migrate(conn)
                broker = add_broker(conn)
                subject = add_subject(conn)
                case = add_case(conn, subject, broker)

                add_request(conn, case, subject, broker, "BR-ABCD2345-01")
                with self.assertRaises(sqlite3.IntegrityError):
                    add_request(conn, case, subject, broker, "BR-ABCD2345-02")
            finally:
                conn.close()

    def test_one_open_task_index(self):
        # PLAN.md WP02 test 5 (N13).
        with temp_home() as home:
            conn = db.connect()
            try:
                db.migrate(conn)
                broker = add_broker(conn)
                subject = add_subject(conn)
                case = add_case(conn, subject, broker)

                add_task(conn, case, broker, "message-1")
                with self.assertRaises(sqlite3.IntegrityError):
                    add_task(conn, case, broker, "message-1")

                # Different task_key values are different tasks.
                add_task(conn, case, broker, "message-2")
                add_task(conn, case, broker, "message-3")
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM human_tasks WHERE status = 'open'"
                    ).fetchone()[0],
                    3,
                )

                # A finished task does not occupy the open slot.
                add_task(conn, case, broker, "message-1", status="done")
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM human_tasks WHERE task_key = ?",
                        ("message-1",),
                    ).fetchone()[0],
                    2,
                )
            finally:
                conn.close()

    def test_integrity_ok_after_migrate(self):
        # PLAN.md WP02 test 6.
        with temp_home() as home:
            conn = db.connect()
            try:
                db.migrate(conn)
                self.assertTrue(db.integrity_ok(conn))
                self.assertEqual(
                    conn.execute("PRAGMA foreign_key_check").fetchall(), []
                )
            finally:
                conn.close()

    def test_checksums_cover_every_migration(self):
        # PLAN.md WP02 test 7, rule 6.0-1 (append-only migrations).
        with temp_home():
            checksum_file = MIGRATIONS_DIR / "CHECKSUMS"
            lines = [
                line.strip()
                for line in checksum_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(lines, "CHECKSUMS is empty")

            recorded: dict[str, str] = {}
            for line in lines:
                parts = line.split()
                self.assertEqual(len(parts), 2, line)
                recorded[parts[0]] = parts[1]

            files = sorted(
                path for path in MIGRATIONS_DIR.iterdir() if path.suffix == ".sql"
            )
            self.assertTrue(files, "no migration files found")
            for path in files:
                number = path.name[:4]
                self.assertIn(number, recorded, f"{path.name} has no CHECKSUMS line")
                self.assertEqual(
                    recorded[number],
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    f"{path.name} changed after it was pinned",
                )
            self.assertEqual(set(recorded), {path.name[:4] for path in files})

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_database_and_backup_files_are_private(self):
        # PLAN.md WP02 test 8 (D28).
        with temp_home() as home:
            conn = db.connect()
            try:
                database = home / paths.DB_NAME
                self.assertTrue(database.is_file())

                target = db.backup(conn, "daily")
                self.assertTrue(target.is_file())
            finally:
                conn.close()

            self.assertEqual(database.stat().st_mode & 0o077, 0)
            self.assertEqual(target.stat().st_mode & 0o077, 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
