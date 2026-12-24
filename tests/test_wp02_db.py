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
                self.assertEqual(db.migrate(conn), [5, 6, 7, 8, 9, 10, 11])  # R42: 0011
                row = conn.execute("SELECT task_key, case_id FROM human_tasks").fetchone()
                self.assertEqual((row["task_key"], row["case_id"]), ("k-dangling", None))
                self.assertTrue(db.integrity_ok(conn))
            finally:
                conn.close()

    def test_r42_migration_0011_gives_a_failed_letter_its_retry_mark_back(self):
        # R42 (finding B).  RED on b51199f: there is no 0011, the row keeps "redrafted: pt not approved" and no
        # reader of the retry (state_reason LIKE 'tempfail%') selects it.  Only the tempfail branch of the mailer ever
        # set state 'failed', so every failed row met a temporary failure and was never accepted by a server
        with temp_home() as home:
            folder = home.parent / "up-to-0010"
            folder.mkdir()
            for path in MIGRATIONS_DIR.glob("00*.sql"):
                if int(path.name[:4]) <= 10:
                    (folder / path.name).write_bytes(path.read_bytes())
            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn, migrations_dir=folder)[-1], 10)
                broker_id = add_broker(conn)
                subject_id = add_subject(conn)
                case_id = add_case(conn, subject_id, broker_id)
                rows = {  # ref: (state, state_reason, attempts)
                    "BR-ABCD2345-01": ("failed", "redrafted: pt not approved", 1),  # lost by v0.3.1-v0.4.1
                    "BR-ABCD2345-02": ("failed", "redrafted: template changed", 2),  # lost the same way
                    "BR-ABCD2345-03": ("failed", None, 1),
                    "BR-ABCD2345-04": ("failed", "tempfail 451 invented", 1),  # never lost: untouched
                    "BR-ABCD2345-05": ("sent", "redrafted: pt not approved", 1),  # sent: untouched
                    "BR-ABCD2345-06": ("drafted", "redrafted: pt not approved", 0),  # never failed: untouched
                }
                for number, (ref, (state, reason, attempts)) in enumerate(rows.items()):
                    add_request(conn, case_id, subject_id, broker_id, ref, parent_ref=f"p{number}")
                    conn.execute("UPDATE requests SET state = ?, state_reason = ?, attempts = ? WHERE ref = ?",
                                 (state, reason, attempts, ref))
                conn.commit()
                self.assertEqual(db.migrate(conn), [11])
                after = {row["ref"]: (row["state"], row["state_reason"], row["attempts"])
                         for row in conn.execute("SELECT ref, state, state_reason, attempts FROM requests")}
                for ref in ("BR-ABCD2345-01", "BR-ABCD2345-02", "BR-ABCD2345-03"):
                    state, reason, attempts = after[ref]
                    self.assertEqual(state, "failed")  # nothing is marked sent or sent twice: only the mark returns
                    self.assertTrue(reason.startswith("tempfail"), reason)
                    self.assertIn("migration 0011", reason)
                    self.assertEqual(attempts, rows[ref][2])  # the 3-attempt limit counts on from where it was
                self.assertIn("redrafted: pt not approved", after["BR-ABCD2345-01"][1])  # the old reason is kept
                for ref in ("BR-ABCD2345-04", "BR-ABCD2345-05", "BR-ABCD2345-06"):
                    self.assertEqual(after[ref], rows[ref])
                self.assertEqual(db.migrate(conn), [])  # applied once
            finally:
                conn.close()

    def test_r42d_migration_0011_cancels_a_lost_letter_of_a_held_case_and_never_revives_it(self):
        # R42d (review F1).  RED on R42c: 0011 put the mark back on every failed row, also on a held case, and the mailer
        # selects by open stage and not paused only, so the next send run sent a letter on a held case.  A letter written
        # before the hold is cancelled with the hold's own reason; one a person ordered after the hold keeps its retry.
        from brokerrights import mailer

        held_reason = "held: a person corrected the class of a reply"  # followup._cancel_unsent_letters
        with temp_home() as home:
            folder = home.parent / "up-to-0010"
            folder.mkdir()
            for path in MIGRATIONS_DIR.glob("00*.sql"):
                if int(path.name[:4]) <= 10:
                    (folder / path.name).write_bytes(path.read_bytes())
            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn, migrations_dir=folder)[-1], 10)
                subject_id = add_subject(conn)
                open_broker = add_broker(conn)
                held_broker = add_broker(conn, "b-held")
                open_case = add_case(conn, subject_id, open_broker)
                held_case = add_case(conn, subject_id, held_broker, ref="BR-HELD2345")
                conn.execute("UPDATE cases SET held_at = ? WHERE id = ?", ("2026-02-01T00:00:00Z", held_case))
                rows = {  # ref: (case, broker, kind, state, state_reason, attempts, created_at)
                    "BR-ABCD2345-01": (open_case, open_broker, "access", "failed", "redrafted: pt not approved", 1, NOW),
                    "BR-HELD2345-01": (held_case, held_broker, "access", "failed", "redrafted: pt not approved", 1, NOW),
                    "BR-HELD2345-02": (held_case, held_broker, "reminder", "failed", None, 2, NOW),
                    # ordered by a person after the hold (tasks letter): the hold never cancelled it, its retry stands
                    "BR-HELD2345-03": (held_case, held_broker, "objection_dm", "failed", "redrafted: template changed", 1,
                                       "2026-03-01T00:00:00Z"),
                    # every try used: never retried, so the hold left it as it was
                    "BR-HELD2345-04": (held_case, held_broker, "readdress", "failed", "redrafted: pt not approved", 3, NOW),
                    "BR-HELD2345-05": (held_case, held_broker, "erasure_objection", "sent", None, 1, NOW),
                }
                for number, (ref, (case_id, broker_id, kind, state, reason, attempts, created)) in enumerate(rows.items()):
                    add_request(conn, case_id, subject_id, broker_id, ref, parent_ref=f"p{number}")
                    conn.execute("UPDATE requests SET kind = ?, state = ?, state_reason = ?, attempts = ?, created_at = ? "
                                 "WHERE ref = ?", (kind, state, reason, attempts, created, ref))
                conn.commit()
                self.assertEqual(db.migrate(conn), [11])
                after = {row["ref"]: (row["state"], row["state_reason"], row["attempts"])
                         for row in conn.execute("SELECT ref, state, state_reason, attempts FROM requests")}
                for ref in ("BR-HELD2345-01", "BR-HELD2345-02"):
                    self.assertEqual(after[ref], ("cancelled", held_reason, rows[ref][5]), ref)
                for ref in ("BR-ABCD2345-01", "BR-HELD2345-03", "BR-HELD2345-04"):
                    state, reason, attempts = after[ref]
                    self.assertEqual(state, "failed", ref)
                    self.assertTrue(reason.startswith("tempfail"), (ref, reason))
                    self.assertEqual(attempts, rows[ref][5], ref)
                self.assertEqual(after["BR-HELD2345-05"], ("sent", None, 1))
                sendable = {str(row["ref"]) for row in mailer._select_sendable(conn)}
                self.assertEqual(sendable, {"BR-ABCD2345-01", "BR-HELD2345-03"})  # nothing the hold would have stopped
                self.assertEqual(db.migrate(conn), [])  # applied once
            finally:
                conn.close()

    def test_r42e_migration_0011_cancels_a_lost_letter_ordered_again_or_answered_meanwhile(self):
        # R42e (G4).  RED on R42d: 0011 gave every lost letter its mark back, so after the upgrade (a) a letter by hand that
        # the person had ordered again from another task went twice, and (b) a lost ID answer (or readdress letter) went out
        # months after the broker had answered its request in substance.  One row per shape; each assertion fails with
        # its statement removed.  A letter still useful keeps its retry.
        import datetime as _dt

        from brokerrights import health, mailer

        lost = "redrafted: pt not approved"
        with temp_home() as home:
            folder = home.parent / "up-to-0010"
            folder.mkdir()
            for path in MIGRATIONS_DIR.glob("00*.sql"):
                if int(path.name[:4]) <= 10:
                    (folder / path.name).write_bytes(path.read_bytes())
            conn = db.connect()
            try:
                self.assertEqual(db.migrate(conn, migrations_dir=folder)[-1], 10)
                subject_id = add_subject(conn)
                broker_id = add_broker(conn)
                other_broker = add_broker(conn, "b-other")
                case_id = add_case(conn, subject_id, broker_id)
                paused_case = add_case(conn, subject_id, other_broker, ref="BR-PAUS2345")
                rows = {  # ref: (case, broker, kind, parent_ref, state, state_reason, attempts, created_at, sent_at)
                    "BR-ABCD2345-01": (case_id, broker_id, "access", "", "sent", None, 1, NOW, "2026-01-05T10:00:00Z"),
                    # (b) the ID answer to -01, lost; the broker sent its data on 02-01: pointless now, cancelled
                    "BR-ABCD2345-02": (case_id, broker_id, "id_wall_reply", "BR-ABCD2345-01", "failed", lost, 1,
                                       "2026-01-10T00:00:00Z", None),
                    # (a) a letter by hand, lost, then ordered again from another task (-04, drafted): cancelled
                    "BR-ABCD2345-03": (case_id, broker_id, "objection_dm", "BR-TASK-A", "failed", lost, 1,
                                       "2026-01-11T00:00:00Z", None),
                    "BR-ABCD2345-04": (case_id, broker_id, "objection_dm", "BR-TASK-B", "drafted", None, 0,
                                       "2026-01-20T00:00:00Z", None),
                    # (a) ordered again, but the later order was cancelled: the lost one keeps its retry
                    "BR-ABCD2345-05": (case_id, broker_id, "withdraw_consent", "BR-TASK-C", "failed", lost, 1,
                                       "2026-01-12T00:00:00Z", None),
                    "BR-ABCD2345-06": (case_id, broker_id, "withdraw_consent", "BR-TASK-D", "cancelled", "x", 0,
                                       "2026-01-21T00:00:00Z", None),
                    # the erasure request is a chain of its own; its ID answer is not answered by the data on -01
                    "BR-ABCD2345-07": (case_id, broker_id, "erasure_objection", "BR-ABCD2345-01", "sent", None, 1,
                                       "2026-01-14T00:00:00Z", "2026-01-15T10:00:00Z"),
                    "BR-ABCD2345-08": (case_id, broker_id, "id_wall_reply", "BR-ABCD2345-07", "failed", lost, 1,
                                       "2026-01-16T00:00:00Z", None),
                    # a readdress of -01 written after the data came: not answered since it was written, keeps its retry
                    "BR-ABCD2345-09": (case_id, broker_id, "readdress", "BR-ABCD2345-01", "failed", lost, 1,
                                       "2026-02-05T00:00:00Z", None),
                    # the H024 case: a refusal after the lost ID answer, whose date stays paused
                    "BR-PAUS2345-01": (paused_case, other_broker, "access", "", "sent", None, 1, NOW,
                                       "2026-01-05T10:00:00Z"),
                    "BR-PAUS2345-02": (paused_case, other_broker, "id_wall_reply", "BR-PAUS2345-01", "failed", lost, 1,
                                       "2026-01-10T00:00:00Z", None),
                }
                for ref, (case, broker, kind, parent, state, reason, attempts, created, sent) in rows.items():
                    add_request(conn, case, subject_id, broker, ref, parent_ref=parent)
                    conn.execute("UPDATE requests SET kind = ?, state = ?, state_reason = ?, attempts = ?, created_at = ?, "
                                 "sent_at = ? WHERE ref = ?", (kind, state, reason, attempts, created, sent, ref))
                ids = {row["ref"]: int(row["id"]) for row in conn.execute("SELECT id, ref FROM requests")}
                replies = [  # (case, request linked by In-Reply-To or None, match, class, needs_review, received_at)
                    (case_id, ids["BR-ABCD2345-01"], "in_reply_to", "data_provided", 0, "2026-02-01T09:00:00Z"),
                    (case_id, ids["BR-ABCD2345-07"], "in_reply_to", "acknowledged", 0, "2026-02-02T09:00:00Z"),
                    # unlinked: by date it answers -07 (the latest letter sent before it), but it waits for review
                    (case_id, None, "domain_only", "refused", 1, "2026-02-03T09:00:00Z"),
                    (paused_case, ids["BR-PAUS2345-01"], "in_reply_to", "refused", 0, "2026-02-01T09:00:00Z"),
                ]
                for number, (case, request, match, cls, review, received) in enumerate(replies):
                    conn.execute("INSERT INTO messages (direction, request_id, case_id, message_id_hdr, received_at, "
                                 "size_bytes, match_method, classification, needs_review, created_at) "
                                 "VALUES ('in', ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                                 (request, case, f"<r42e-{number}@example.net>", received, match, cls, review, NOW))
                conn.execute("INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, paused_from, "
                             "status, created_at, updated_at) VALUES (?, ?, 'statutory_response', '2026-01-05', "
                             "'2026-02-05', 'L03', '2026-01-09', 'open', ?, ?)",
                             (paused_case, ids["BR-PAUS2345-01"], NOW, NOW))
                conn.commit()
                self.assertEqual(db.migrate(conn), [11])
                after = {row["ref"]: (row["state"], str(row["state_reason"] or ""), row["attempts"])
                         for row in conn.execute("SELECT ref, state, state_reason, attempts FROM requests")}
                for ref in ("BR-ABCD2345-02", "BR-PAUS2345-02"):  # (b)
                    state, reason, attempts = after[ref]
                    self.assertEqual(state, "cancelled", ref)
                    self.assertTrue(reason.startswith("answered: the broker answered " + rows[ref][3]), (ref, reason))
                    self.assertIn("in substance", reason)
                    self.assertEqual(attempts, 1)
                state, reason, _attempts = after["BR-ABCD2345-03"]  # (a)
                self.assertEqual(state, "cancelled")
                self.assertTrue(reason.startswith("superseded: a later objection_dm letter"), reason)
                for ref in ("BR-ABCD2345-05", "BR-ABCD2345-08", "BR-ABCD2345-09"):  # still useful: the mark is back
                    state, reason, attempts = after[ref]
                    self.assertEqual(state, "failed", ref)
                    self.assertTrue(reason.startswith("tempfail"), (ref, reason))
                    self.assertEqual(attempts, 1, ref)
                for ref in ("BR-ABCD2345-01", "BR-ABCD2345-04", "BR-ABCD2345-06", "BR-ABCD2345-07", "BR-PAUS2345-01"):
                    state, reason, attempts = after[ref]
                    self.assertEqual((state, reason or None, attempts), rows[ref][4:7], ref)
                sendable = {str(row["ref"]) for row in mailer._select_sendable(conn)}
                self.assertLessEqual({"BR-ABCD2345-05", "BR-ABCD2345-08", "BR-ABCD2345-09"}, sendable)
                self.assertEqual({"BR-ABCD2345-02", "BR-ABCD2345-03", "BR-PAUS2345-02"} & sendable, set())
                # the cancelled ID answer leaves the refused case's date paused with nothing to restart it: H024 names it
                # (with the mark given back, the letter would wait for its retry and H024 would stay silent)
                found = []
                health._work(conn, _dt.date(2026, 3, 1), found)
                self.assertIn("1 response deadline(s) are paused",
                              next(item["message"] for item in found if item["code"] == "H024"))
                self.assertEqual(db.migrate(conn), [])  # applied once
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
