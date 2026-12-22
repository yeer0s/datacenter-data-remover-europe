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

    def test_migration_0005_with_a_dangling_reference_names_the_row_and_the_repair(self):
        # FIX36: a populated 0004 database with a task whose case is gone.
        import contextlib as _ctx
        import io

        from brokerrights import cli
        from .helpers import human_gate_passes

        with temp_home() as home:
            folder = home.parent / "up-to-0004"
            folder.mkdir()
            for path in MIGRATIONS_DIR.glob("000[1-4]_*.sql"):
                (folder / path.name).write_bytes(path.read_bytes())
            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn, migrations_dir=folder), [1, 2, 3, 4])
                add_broker(conn)
                conn.execute("PRAGMA foreign_keys=OFF")
                add_task(conn, 999, "b-example", "k-dangling")  # case 999 does not exist
                conn.execute("PRAGMA foreign_keys=ON")

                with self.assertRaises(SafetyRefusal) as caught:
                    db.migrate(conn)
                message = str(caught.exception)
                self.assertIn("0005", message)
                self.assertIn("human_tasks id 1", message)
                self.assertIn("case_id", message)
                self.assertIn("db repair-dangling", message)
                self.assertEqual(user_version(conn), 4)  # rolled back, nothing lost
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM human_tasks").fetchone()[0], 1)
            finally:
                conn.close()

            out = io.StringIO()
            self.addCleanup(cli._close_logging)
            with human_gate_passes(), _ctx.redirect_stdout(out):
                code = cli.main(["db", "repair-dangling"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn("cleared human_tasks id 1", out.getvalue())

            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn), [5, 6, 7, 8, 9, 10])
                row = conn.execute("SELECT task_key, case_id FROM human_tasks").fetchone()
                self.assertEqual((row["task_key"], row["case_id"]), ("k-dangling", None))
                self.assertTrue(db.integrity_ok(conn))
            finally:
                conn.close()

    def _repair(self):
        import contextlib as _ctx
        import io

        from brokerrights import cli
        from .helpers import human_gate_passes

        out = io.StringIO()
        self.addCleanup(cli._close_logging)
        with human_gate_passes(), _ctx.redirect_stdout(out):
            code = cli.main(["db", "repair-dangling"])
        return code, out.getvalue()

    def test_repair_dangling_clears_only_what_blocks_the_migration(self):
        # FIX42: the evidence link messages.eml_receipt_seq never blocked 0005.
        with temp_home():
            conn = db.connect()
            try:
                db.migrate(conn)
                add_broker(conn)
                conn.execute("PRAGMA foreign_keys=OFF")
                add_task(conn, 999, "b-example", "k-dangling")
                conn.execute(
                    "INSERT INTO messages (direction, message_id_hdr, received_at, "
                    "eml_receipt_seq, size_bytes, created_at) "
                    "VALUES ('in', '<m@example.net>', ?, 999, 1, ?)",
                    (NOW, NOW))
                conn.execute("PRAGMA foreign_keys=ON")
            finally:
                conn.close()

            code, text = self._repair()
            self.assertEqual(code, 0, text)
            self.assertIn("cleared human_tasks id 1", text)
            self.assertNotIn("cleared messages", text)
            self.assertIn("left alone", text)

            conn = db.connect()
            try:
                self.assertEqual(
                    conn.execute("SELECT eml_receipt_seq FROM messages").fetchone()[0], 999)
                self.assertIsNone(
                    conn.execute("SELECT case_id FROM human_tasks").fetchone()[0])
            finally:
                conn.close()

    def test_repair_dangling_names_both_tasks_when_clearing_would_collide(self):
        # FIX42: two open tasks with the same kind and key end up identical.
        with temp_home():
            conn = db.connect()
            try:
                db.migrate(conn)
                add_broker(conn)
                conn.execute("PRAGMA foreign_keys=OFF")
                add_task(conn, 999, "b-example", "k-same")
                add_task(conn, None, "b-example", "k-same")
                conn.execute("PRAGMA foreign_keys=ON")
            finally:
                conn.close()

            code, text = self._repair()
            self.assertNotEqual(code, 0, text)
            self.assertIn("open tasks 1 and 2", text)
            self.assertIn("tasks dismiss 2", text)

            conn = db.connect()
            try:
                self.assertEqual(
                    conn.execute("SELECT case_id FROM human_tasks WHERE id = 1").fetchone()[0],
                    999)
            finally:
                conn.close()

    def test_repair_dangling_is_refused_for_an_agent(self):
        from brokerrights import cli

        with temp_home():
            os.environ["BR_AGENT"] = "1"
            self.addCleanup(cli._close_logging)
            self.assertNotEqual(cli.main(["db", "repair-dangling"]), 0)

    def _dangling_evidence_home(self):
        conn = db.connect()
        try:
            db.migrate(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO messages (direction, message_id_hdr, received_at, "
                "eml_receipt_seq, size_bytes, created_at) "
                "VALUES ('in', '<m@example.net>', ?, 999, 1, ?)", (NOW, NOW))
            conn.execute("PRAGMA foreign_keys=ON")
        finally:
            conn.close()

    def test_fix48_a_dangling_evidence_link_is_named_and_points_to_a_person(self):
        # FIX48 D: the preflight, db check and H001 name the rows and the person-only way out.
        import contextlib as _ctx
        import io
        from types import SimpleNamespace
        from unittest import mock

        from brokerrights import cli, routine
        from .helpers import person_at_terminal

        with temp_home():
            self._dangling_evidence_home()
            conn = db.connect()
            try:
                self.assertFalse(db.integrity_ok(conn))
                with mock.patch("brokerrights.util.lock_held_by_me", return_value=True):
                    with self.assertRaises(SafetyRefusal) as caught:
                        routine.preflight(SimpleNamespace(conn=conn))
                message = str(caught.exception)
                for needle in ("messages id 1", "eml_receipt_seq", "never cleared silently",
                               "db repair-dangling --evidence", "CLEAR EVIDENCE LINK"):
                    self.assertIn(needle, message)
            finally:
                conn.close()
            out = io.StringIO()
            self.addCleanup(cli._close_logging)
            with person_at_terminal(), _ctx.redirect_stdout(out):
                self.assertNotEqual(cli.main(["db", "check"]), 0)
            self.assertIn("db repair-dangling --evidence", out.getvalue())

    def test_fix48_evidence_repair_clears_the_link_and_records_a_receipt(self):
        import contextlib as _ctx
        import io
        import json

        from brokerrights import cli
        from .helpers import human_gate_passes

        with temp_home():
            self._dangling_evidence_home()
            self._repair()  # the plain repair still leaves the evidence link alone
            conn = db.connect()
            try:
                self.assertEqual(
                    conn.execute("SELECT eml_receipt_seq FROM messages").fetchone()[0], 999)
            finally:
                conn.close()
            out = io.StringIO()
            self.addCleanup(cli._close_logging)
            with human_gate_passes(), _ctx.redirect_stdout(out):
                code = cli.main(["db", "repair-dangling", "--evidence"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn("cleared messages id 1", out.getvalue())
            conn = db.connect()
            try:
                self.assertIsNone(
                    conn.execute("SELECT eml_receipt_seq FROM messages").fetchone()[0])
                self.assertTrue(db.integrity_ok(conn))
                row = conn.execute(
                    "SELECT meta_json FROM receipts WHERE kind = 'human_decision'").fetchone()
                meta = json.loads(row[0])
                self.assertEqual(meta["decision"], "db_clear_evidence_link")
                self.assertEqual(meta["cleared"],
                                 [{"message_id": 1, "missing_receipt_seq": 999}])
            finally:
                conn.close()

    def test_fix48_evidence_repair_is_refused_for_an_agent(self):
        from brokerrights import cli

        with temp_home():
            self._dangling_evidence_home()
            os.environ["BR_AGENT"] = "1"
            self.addCleanup(cli._close_logging)
            self.assertNotEqual(cli.main(["db", "repair-dangling", "--evidence"]), 0)
            conn = db.connect()
            try:
                self.assertEqual(
                    conn.execute("SELECT eml_receipt_seq FROM messages").fetchone()[0], 999)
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
