"""Tests for WP03: receipts, the hash chain, verify, export and purge.

Every test runs against a fresh ``$BR_HOME`` with the real migrations, so the
``receipts`` table and its links to cases/requests/messages are the ones the
application will use.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import tempfile
import unittest
from pathlib import Path

from brokerrights import db, receipts, util
from brokerrights.errors import SafetyRefusal

from .helpers import clean_env, human_gate_passes

NOW = "2026-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_writable(root: Path) -> None:
    """Undo 0444 receipt modes so Windows can remove the temp directory."""
    for directory, _subdirs, filenames in os.walk(root, topdown=False):
        for name in filenames:
            try:
                os.chmod(Path(directory) / name, 0o666)
            except OSError:
                pass
        try:
            os.chmod(directory, 0o777)
        except OSError:
            pass


@contextlib.contextmanager
def temp_home(**env):
    """Fresh temporary home and a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        try:
            with clean_env(BR_HOME=str(home), **env):
                yield home
        finally:
            _make_writable(Path(tmp))


@contextlib.contextmanager
def database():
    """Open and migrate a database for the current ``$BR_HOME``."""
    conn = db.connect()
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


def add_subject_case(
    conn,
    *,
    closed_at: str | None = None,
    ref: str = "BR-ABCD2345",
) -> tuple[int, int]:
    """Create one broker, subject and case; return ``(case_id, subject_id)``."""
    conn.execute(
        "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, "
        "first_seen, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "b-example",
            "Example Broker",
            '["example.net"]',
            "in_scope",
            "test",
            NOW,
            NOW,
        ),
    )
    cursor = conn.execute(
        "INSERT INTO subjects (label, full_name, country, mandate, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("me", "Pessoa Exemplo", "PT", "self", NOW),
    )
    subject_id = int(cursor.lastrowid)
    cursor = conn.execute(
        "INSERT INTO cases (ref, subject_id, broker_id, stage, opened_at, "
        "updated_at, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ref, subject_id, "b-example", "closed_no_data", NOW, NOW, closed_at),
    )
    return int(cursor.lastrowid), subject_id


def add_request(conn, case_id: int, subject_id: int, ref: str = "BR-ABCD2345-01") -> int:
    cursor = conn.execute(
        "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, "
        "parent_ref, language, template_id, template_sha256, state, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ref,
            case_id,
            subject_id,
            "b-example",
            "access",
            1,
            "",
            "en",
            "en/access",
            "0" * 64,
            "planned",
            NOW,
            NOW,
        ),
    )
    return int(cursor.lastrowid)


def add_message(
    conn,
    case_id: int,
    request_id: int,
    message_id_hdr: str = "<message-1@example.net>",
) -> int:
    cursor = conn.execute(
        "INSERT INTO messages (direction, request_id, case_id, broker_id, "
        "message_id_hdr, received_at, size_bytes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("out", request_id, case_id, "b-example", message_id_hdr, NOW, 0, NOW),
    )
    return int(cursor.lastrowid)


def receipt_row(conn, seq: int):
    return conn.execute(
        "SELECT * FROM receipts WHERE seq = ?", (seq,)
    ).fetchone()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestReceipts(unittest.TestCase):
    """WP03: hash chain, tamper detection, write-once content and purge."""

    def test_three_stores_verify_ok_and_head_is_third_row_hash(self):
        # PLAN.md WP03 test 1.
        with temp_home():
            with database() as conn:
                seqs = [
                    receipts.store(conn, "outbound_eml", b"one", {"n": 1}, ext="eml"),
                    receipts.store(conn, "smtp_transcript", None, {"n": 2}),
                    receipts.store(conn, "form_proof", b"three", {"n": 3}, ext="pdf"),
                ]

                result = receipts.verify(conn)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["rows"], 3)
                self.assertEqual(seqs, [1, 2, 3])

                third = conn.execute(
                    "SELECT row_hash FROM receipts WHERE seq = 3"
                ).fetchone()[0]
                self.assertEqual(result["head"], third)
                self.assertEqual(result["errors"], [])

    def test_changing_one_byte_of_a_content_file_is_detected(self):
        # PLAN.md WP03 test 2.
        with temp_home() as home:
            with database() as conn:
                receipts.store(conn, "outbound_eml", b"alpha", {}, ext="eml")
                changed_seq = receipts.store(
                    conn, "outbound_eml", b"bravo", {}, ext="eml"
                )
                receipts.store(conn, "outbound_eml", b"charlie", {}, ext="eml")

                row = receipt_row(conn, changed_seq)
                path = home / row["content_path"]
                self.assertTrue(path.is_file())

                # The file is read-only; make it writable, then flip one byte.
                os.chmod(path, 0o666)
                content = bytearray(path.read_bytes())
                content[0] ^= 0xFF
                path.write_bytes(bytes(content))

                result = receipts.verify(conn)
                self.assertFalse(result["ok"])
                seqs = {error["seq"] for error in result["errors"]}
                self.assertIn(changed_seq, seqs)

    def test_meta_tampering_reports_row_and_next_link(self):
        # PLAN.md WP03 test 3.
        with temp_home():
            with database() as conn:
                receipts.store(conn, "outbound_eml", b"one", {"n": 1}, ext="eml")
                receipts.store(conn, "outbound_eml", b"two", {"n": 2}, ext="eml")
                receipts.store(conn, "outbound_eml", b"three", {"n": 3}, ext="eml")

                conn.execute(
                    "UPDATE receipts SET meta_json = '{}' WHERE seq = 2"
                )

                result = receipts.verify(conn)
                self.assertFalse(result["ok"])
                seqs = {error["seq"] for error in result["errors"]}
                self.assertIn(2, seqs)
                self.assertIn(3, seqs)

    def test_same_content_twice_gives_two_rows_and_one_file(self):
        # PLAN.md WP03 test 4.
        with temp_home() as home:
            with database() as conn:
                content = b"exactly the same evidence bytes"
                first = receipts.store(
                    conn, "outbound_eml", content, {"copy": 1}, ext="eml"
                )
                second = receipts.store(
                    conn, "outbound_eml", content, {"copy": 2}, ext="eml"
                )

                self.assertNotEqual(first, second)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 2
                )

                files = [
                    path
                    for path in (home / "receipts").rglob("*")
                    if path.is_file()
                ]
                self.assertEqual(len(files), 1, files)
                self.assertEqual(files[0].read_bytes(), content)

    def test_purge_removes_files_keeps_rows_and_chain_valid(self):
        # PLAN.md WP03 test 5.
        with temp_home() as home:
            with database() as conn:
                case_id, subject_id = add_subject_case(
                    conn, closed_at="2020-01-01"
                )
                request_id = add_request(conn, case_id, subject_id)
                message_id = add_message(conn, case_id, request_id)

                purged_seq = receipts.store(
                    conn,
                    "outbound_eml",
                    b"old evidence",
                    {"case": case_id},
                    ref_table="messages",
                    ref_id=str(message_id),
                    ext="eml",
                )
                path = home / receipt_row(conn, purged_seq)["content_path"]
                self.assertTrue(path.is_file())

                with human_gate_passes():
                    result = receipts.purge(conn, _dt.date(2021, 1, 1))

                self.assertEqual(result["purged_seqs"], [purged_seq])
                self.assertFalse(path.exists())
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 2
                )

                verification = receipts.verify(conn)
                self.assertTrue(verification["ok"], verification)

                purge_row = conn.execute(
                    "SELECT * FROM receipts WHERE kind = 'purge'"
                ).fetchone()
                self.assertIsNotNone(purge_row)
                meta = json.loads(purge_row["meta_json"])
                self.assertEqual(meta["purged_seqs"], [purged_seq])
                self.assertEqual(meta["closed_before"], "2021-01-01")
                self.assertEqual(meta["count"], 1)

    def test_no_module_updates_or_deletes_receipt_rows(self):
        # PLAN.md WP03 test 6.
        package = Path(receipts.__file__).resolve().parent
        offenders = []
        for path in sorted(package.rglob("*.py")):
            text = path.read_text(encoding="utf-8").upper()
            if "UPDATE RECEIPTS" in text or "DELETE FROM RECEIPTS" in text:
                offenders.append(str(path))
        self.assertEqual(offenders, [])

    def test_store_refuses_secret_but_allows_broker_addresses(self):
        # PLAN.md WP03 test 7.
        password = "test-pw-5f2c9a71e3"
        with temp_home(BR_SMTP_PASSWORD=password):
            with database() as conn:
                with self.assertRaises(SafetyRefusal):
                    receipts.store(
                        conn,
                        "outbound_eml",
                        None,
                        {"note": f"password was {password}"},
                    )

                seq = receipts.store(
                    conn,
                    "outbound_eml",
                    None,
                    {"to": "privacy@pt-people.example", "note": "example"},
                )
                row = receipt_row(conn, seq)
                meta = json.loads(row["meta_json"])
                self.assertEqual(meta["to"], "privacy@pt-people.example")
                self.assertEqual(meta["note"], "example")
                self.assertEqual(row["content_sha256"], util.sha256_hex(b""))

    def test_row_hash_covers_every_stored_column(self):
        # PLAN.md WP03 test 8 (m4).
        mutations = {
            "ref_id": "UPDATE receipts SET ref_id = 'x' WHERE seq = 2",
            "ref_table": "UPDATE receipts SET ref_table = 'cases' WHERE seq = 2",
            "content_path": (
                "UPDATE receipts SET content_path = 'receipts/x.bin' WHERE seq = 2"
            ),
            "created_at": (
                "UPDATE receipts SET created_at = '2000-01-01T00:00:00Z' "
                "WHERE seq = 2"
            ),
        }

        for column, statement in mutations.items():
            with self.subTest(column=column):
                with temp_home():
                    with database() as conn:
                        receipts.store(
                            conn,
                            "outbound_eml",
                            b"one",
                            {"n": 1},
                            ref_table="messages",
                            ref_id="1",
                            ext="eml",
                        )
                        receipts.store(
                            conn,
                            "outbound_eml",
                            b"two",
                            {"n": 2},
                            ref_table="messages",
                            ref_id="2",
                            ext="eml",
                        )
                        receipts.store(
                            conn,
                            "outbound_eml",
                            b"three",
                            {"n": 3},
                            ref_table="messages",
                            ref_id="3",
                            ext="eml",
                        )

                        conn.execute(statement)
                        result = receipts.verify(conn)
                        self.assertFalse(result["ok"], (column, result))
                        self.assertIn(
                            2, {error["seq"] for error in result["errors"]}
                        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
